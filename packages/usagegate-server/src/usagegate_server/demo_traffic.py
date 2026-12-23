import argparse
import asyncio
import json
import os
import random
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from usagegate_core.admission import (
    AdmissionRequest,
    AdmissionResult,
    BoundQuality,
    Decision,
    new_reservation_id,
)
from usagegate_core.events import AttemptOutcome, Fact, FactKind, UsageFact
from usagegate_core.money import InvalidAmountError, NanoUSD, format_usd, parse_decimal
from usagegate_core.usage import UsageStatus
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.auth import Principal, Scope
from usagegate_server.db.demo_traffic import create_traffic_node, node_counter
from usagegate_server.db.errors import ContentionError
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.db.poster import audit, organizations, process
from usagegate_server.ingest import ingest

# Real 1,000-request / $10-budget demo traffic against the production admission path.
#
# Run inside the demo API container (or anywhere with USAGEGATE_DATABASE_URL + an initialized
# organization). It creates an isolated lifetime budget node selected by a fresh demo tag, sends
# real ``AdmissionStore.admit`` calls concurrently, settles the allowed requests through the
# same ingestion/poster path used by the SDK, and prints a JSON summary with timing metrics.
# No UI rows are fabricated.


NANO_USD = 1_000_000_000
MAX_DEMO_REQUESTS = 100_000
CONTENTION_TIMEOUT_S = 60.0
MAX_BACKOFF_S = 0.25


def _request(run_id: str, *, provider: str, model: str, api: str, bound: int) -> AdmissionRequest:
    return AdmissionRequest(
        reservation_id=new_reservation_id(),
        logical_call_id=new_reservation_id(),
        tags={"demo_traffic": run_id, "customer": "demo-traffic"},
        bound_nano=bound,
        bound_quality=BoundQuality.PROVISIONAL,
        provider=provider,
        api=api,
        model=model,
        lease_seconds=120,
    )


def _facts(
    reservation_id: uuid.UUID,
    *,
    instance: str,
    provider: str,
    model: str,
    api: str,
    at: datetime,
    first_seq: int,
) -> list[Fact]:
    intent_id = new_reservation_id()
    intent = Fact(
        event_id=new_reservation_id(),
        instance_id=instance,
        local_seq=first_seq,
        sequence=1,
        reservation_id=reservation_id,
        occurred_at=at,
        kind=FactKind.ATTEMPT_INTENT,
        attempt_no=1,
        intent_id=intent_id,
    )
    usage = UsageFact(
        provider=provider,
        api=api,
        model_requested=model,
        model=model,
        status=UsageStatus.COMPLETE,
        confirmed=(("input.text", 1000),),
        lower_bounds=(),
        estimated=(),
        occurred_at=at,
        source="demo-traffic",
    )
    finish = Fact(
        event_id=new_reservation_id(),
        instance_id=instance,
        local_seq=first_seq + 1,
        sequence=2,
        reservation_id=reservation_id,
        occurred_at=at,
        kind=FactKind.ATTEMPT_FINISHED,
        attempt_no=1,
        intent_id=intent_id,
        outcome=AttemptOutcome.EXACT,
        usage=usage,
    )
    close = Fact(
        event_id=new_reservation_id(),
        instance_id=instance,
        local_seq=first_seq + 2,
        sequence=3,
        reservation_id=reservation_id,
        occurred_at=at,
        kind=FactKind.RESERVATION_SETTLED,
        attempts=1,
        tags=(),
    )
    return [intent, finish, close]


async def _admit(
    store: AdmissionStore, org_id: uuid.UUID, request: AdmissionRequest
) -> AdmissionResult:
    """Client behaviour on contention: retry the same id with jitter (FAILURE_SEMANTICS §3.1)."""
    give_up = time.monotonic() + CONTENTION_TIMEOUT_S
    delay = 0.01
    while True:
        try:
            return await store.admit(org_id, request)
        except ContentionError:
            if time.monotonic() >= give_up:
                raise
        await asyncio.sleep(random.uniform(0, delay))  # noqa: S311 - jitter, not security
        delay = min(delay * 2, MAX_BACKOFF_S)


async def _create_node(pool: Pool, org_id: uuid.UUID, run_id: str, budget_nano: int) -> uuid.UUID:
    node_id = uuid.uuid4()
    await create_traffic_node(pool, org_id, node_id, run_id, budget_nano)
    return node_id


async def run(
    pool: Pool,
    *,
    org_id: uuid.UUID,
    requests: int,
    budget_nano: int,
    bound_nano: int,
    provider: str = "google",
    model: str = "gemini-2.5-flash",
    api: str = "generate_content",
    concurrency: int = 32,
) -> dict[str, Any]:
    if requests < 1 or requests > MAX_DEMO_REQUESTS:
        raise ValueError("requests must be in [1, 100000]")
    if budget_nano < 1 or bound_nano < 1:
        raise ValueError("budget and bound must be positive nano-USD integers")
    run_id = uuid.uuid4().hex
    started = time.perf_counter()
    node_id = await _create_node(pool, org_id, run_id, budget_nano)
    store = AdmissionStore(pool)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    results: list[tuple[int, Any]] = []

    async def one(index: int) -> None:
        async with semaphore:
            request = _request(run_id, provider=provider, model=model, api=api, bound=bound_nano)
            decision = await _admit(store, org_id, request)
            results.append((index, decision))

    await asyncio.gather(*(one(i) for i in range(requests)))
    admitted_elapsed = time.perf_counter() - started
    allowed = [decision for _index, decision in results if decision.decision is Decision.ADMITTED]
    denied = [decision for _index, decision in results if decision.decision is Decision.DENIED]
    allowed_ids = [decision.reservation_id for decision in allowed]

    # Settle every allowed call through the normal fact ingest + poster path. This releases the
    # unused hold and writes balanced journal entries, proving the ledger reconciles afterward.
    instance = f"demo-traffic-{run_id[:20]}"
    facts: list[Fact] = []
    now = datetime.now(UTC)
    for position, reservation_id in enumerate(allowed_ids):
        facts.extend(
            _facts(
                reservation_id,
                instance=instance,
                provider=provider,
                model=model,
                api=api,
                at=now,
                first_seq=position * 3 + 1,
            )
        )
    if facts:
        who = Principal(org_id, "demo-traffic", frozenset({Scope.INGEST}), None)
        for start in range(0, len(facts), 900):
            chunk = facts[start : start + 900]
            # Re-number local_seq for each batch: the server requires contiguous sequences
            # scoped to the instance; split batches use distinct instance suffixes.
            batch_instance = f"{instance}-{start}"
            offset = start
            normalised = [
                Fact(
                    event_id=fact.event_id,
                    instance_id=batch_instance,
                    local_seq=fact.local_seq - offset,
                    sequence=fact.sequence,
                    reservation_id=fact.reservation_id,
                    occurred_at=fact.occurred_at,
                    kind=fact.kind,
                    attempt_no=fact.attempt_no,
                    intent_id=fact.intent_id,
                    outcome=fact.outcome,
                    usage=fact.usage,
                    attempts=fact.attempts,
                    tags=fact.tags,
                )
                for fact in chunk
            ]
            await ingest(
                pool,
                who,
                json.dumps([item.to_json_dict() for item in normalised]).encode("utf-8"),
            )
        while await process(pool, org_id, 1000):
            pass

    counter = await node_counter(pool, org_id, node_id)
    differences = await audit(pool, org_id)
    summary = {
        "organization_id": str(org_id),
        "node_id": str(node_id),
        "requests": requests,
        "budget_nano": budget_nano,
        "budget_display": format_usd(NanoUSD(budget_nano)),
        "bound_nano": bound_nano,
        "allowed": len(allowed),
        "denied": len(denied),
        "denied_reasons": sorted(
            {str(decision.denied_reason) for decision in denied if decision.denied_reason}
        ),
        "admitted_in_seconds": round(admitted_elapsed, 3),
        "total_seconds": round(time.perf_counter() - started, 3),
        "counter": counter,
        "financial_audit_differences": len(differences),
    }
    if differences:
        summary["financial_audit_sample"] = differences[:5]
    return summary


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Run real demo traffic against UsageGate")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--budget", default="10", help="budget in USD as an exact decimal string")
    parser.add_argument("--budget-nano", type=int, help="exact budget in nano-USD (preferred)")
    parser.add_argument("--bound-nano", type=int, help="per-request bound in nano-USD")
    parser.add_argument("--provider", default="google")
    parser.add_argument("--model", default="gemini-2.5-flash")
    parser.add_argument("--api", default="generate_content")
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--org", default=os.environ.get("USAGEGATE_DEMO_ORG", ""))
    args = parser.parse_args()
    if args.budget_nano is not None:
        budget_nano = args.budget_nano
    else:
        try:
            exact = parse_decimal(args.budget) * NANO_USD
        except InvalidAmountError as error:
            raise SystemExit("--budget must be an exact decimal amount") from error
        if exact.denominator != 1:
            raise SystemExit("--budget has more than nano-USD precision")
        budget_nano = int(exact)
    bound_nano = args.bound_nano if args.bound_nano is not None else NANO_USD
    dsn = os.environ.get("USAGEGATE_DATABASE_URL")
    if not dsn:
        raise SystemExit("USAGEGATE_DATABASE_URL is required")
    pool = create_pool(PoolSettings(conninfo=dsn, min_size=1, max_size=max(4, args.concurrency)))
    await pool.open(wait=True)
    try:
        if args.org:
            org_id = uuid.UUID(args.org)
        else:
            candidates = await organizations(pool)
            if not candidates:
                raise SystemExit("no organization found; run initialization or demo seed first")
            org_id = candidates[0]
        summary = await run(
            pool,
            org_id=org_id,
            requests=args.requests,
            budget_nano=budget_nano,
            bound_nano=bound_nano,
            provider=args.provider,
            model=args.model,
            api=args.api,
            concurrency=args.concurrency,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))  # noqa: T201
        if summary["financial_audit_differences"]:
            raise SystemExit(1)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(_main())
