import json
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from builders import USD
from conftest import Tenant
from offline import Holder, lease_policy, principal

from usagegate_core.admission import MeasuredRequest, new_reservation_id
from usagegate_core.bounds import CostEnvelope, bound_measurement, measure_request
from usagegate_core.client_leases import OfflineCall
from usagegate_core.events import AttemptOutcome, Fact, FactKind
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.pricing import PriceCatalog, builtin_catalog_for, dumps_catalog
from usagegate_core.providers import adapter_for
from usagegate_core.report import ReportFact
from usagegate_core.spool import Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.db.poster import process
from usagegate_server.ingest import ingest
from usagegate_server.management.catalog import activate, stage
from usagegate_server.management.models import Change, Snapshot
from usagegate_server.pricing import PriceBook, Prices

# Bounds and charges computed by the server from measurements and usage reports. Expected amounts
# are worked out by hand from the shipped prices of gpt-4o-mini, in nano-USD per token:
# standard 150 input, 75 cached input, 600 output; priority 250 input, 1000 output.

pytestmark = pytest.mark.anyio
PEPPER = secrets.token_bytes(32)
MODEL = "gpt-4o-mini"
HELLO = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}], "max_tokens": 64}
# "hello" + "user" = 9 bytes, 8 tokens per request and 8 per message; the priority tier costs most.
HELLO_BOUND = 25 * 250 + 64 * 1000
USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 500,
    "total_tokens": 1500,
    "prompt_tokens_details": {"cached_tokens": 200},
}
CHARGE = 800 * 150 + 200 * 75 + 500 * 600


def measured(request: dict[str, Any] | None = None) -> RequestMeasurement:
    return measure_request("openai", "chat.completions", request or HELLO)


def body(*requests: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {
        "reservation_id": str(new_reservation_id()),
        "logical_call_id": str(uuid.uuid4()),
        "tags": {},
        "provider": "openai",
        "api": "chat.completions",
        "model": MODEL,
        "lease_seconds": 60,
        "measurements": [measured(r).to_json_dict() for r in requests or (HELLO,)],
        **overrides,
    }


def held(tenant: Tenant) -> int:
    (row,) = tenant.query("SELECT coalesce(sum(held_nano), 0)::bigint AS n FROM budget_counters")
    total: int = row["n"]
    return total


@pytest.fixture
async def http(
    store: AdmissionStore, pool: Pool, tenant: Tenant
) -> AsyncIterator[httpx.AsyncClient]:
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT, Scope.INGEST}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store, Authenticator(pool, PEPPER))),
        base_url="http://api",
        headers={"Authorization": f"Bearer {key.token}"},
    ) as client:
        yield client


def catalog(factor: int) -> PriceCatalog:
    """The shipped catalog, with every price of the model multiplied."""
    shipped = builtin_catalog_for("openai")
    return replace(
        shipped,
        version=f"times-{factor}",
        models=tuple(m for m in shipped.models if m.model == MODEL),
        rules=tuple(
            replace(r, nano_per_block=r.nano_per_block * factor)
            for r in shipped.rules
            if r.model == MODEL
        ),
        multipliers=tuple(m for m in shipped.multipliers if m.model in (None, MODEL)),
    )


async def set_prices(pool: Pool, tenant: Tenant, factor: int, version: int = 0) -> None:
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIN}))
    who = await Authenticator(pool, PEPPER).authenticate(key.token, Scope.ADMIN)
    snapshot = Snapshot(reason="test", snapshot=dumps_catalog(catalog(factor)))
    digest = (await stage(pool=pool, b=snapshot, who=who))["fingerprint"]
    await activate(pool=pool, who=who, digest=digest, b=Change(version=version, reason="test"))


# --------------------------------------------------------------------------------- admission


async def test_the_bound_is_computed_and_can_be_reproduced(
    http: httpx.AsyncClient, tenant: Tenant
) -> None:
    node = tenant.node(USD)
    request = body(envelope=True)
    answer = await http.post("/v1/admissions", json=request)
    decision = answer.json()
    assert answer.status_code == 200, answer.text
    assert (decision["decision"], decision["replay"]) == ("admitted", False)
    assert decision["hold_nano"] == decision["bound_nano"] == HELLO_BOUND == 70_250
    assert decision["bound_quality"] == "partial"
    assert decision["reasons"]
    assert tenant.counter(node)["held_nano"] == HELLO_BOUND

    (row,) = tenant.query("SELECT bound_nano, bound_quality, bound_basis FROM reservations")
    basis = row["bound_basis"]
    assert basis["measurement"] == request["measurements"][0]
    (stored,) = tenant.query(
        "SELECT envelope FROM cost_envelopes WHERE envelope_id = %s", basis["envelope_id"]
    )
    envelope = CostEnvelope.from_json_dict(stored["envelope"])
    measurement = RequestMeasurement.from_json_dict(
        basis["measurement"], provider="openai", api="chat.completions", model=MODEL
    )
    assert bound_measurement(envelope, measurement).hold_nano == row["bound_nano"]
    rates = decision["rates"]
    assert CostEnvelope.from_json_dict(rates["envelope"]) == envelope
    assert 0 < rates["envelope_lifetime_ms"] <= 24 * 3600 * 1000


async def test_a_quote_reserves_nothing(http: httpx.AsyncClient, tenant: Tenant) -> None:
    tenant.node(USD)
    asked = {k: v for k, v in body().items() if k in ("provider", "api", "model")}
    answer = await http.post("/v1/quotes", json={**asked, "measurement": measured().to_json_dict()})
    quote = answer.json()
    assert (quote["bound_nano"], quote["input_tokens"], quote["output_tokens"]) == (70_250, 25, 64)
    assert tenant.query("SELECT 1 FROM reservations") == []
    assert held(tenant) == 0


async def test_a_batch_reserves_the_sum(http: httpx.AsyncClient, tenant: Tenant) -> None:
    node = tenant.node(USD)
    long = {**HELLO, "messages": [{"role": "user", "content": "hello" * 3}]}
    answer = await http.post("/v1/admissions", json=body(HELLO, long, HELLO))
    expected = 3 * HELLO_BOUND + 10 * 250
    assert answer.json()["bound_nano"] == expected
    assert tenant.counter(node)["held_nano"] == expected
    (row,) = tenant.query("SELECT bound_basis FROM reservations")
    assert len(row["bound_basis"]["measurements"]) == len(row["bound_basis"]["envelope_ids"]) == 3


@pytest.mark.invariant("S3")
async def test_unverified_bounds_are_refused_before_anything_is_reserved(
    http: httpx.AsyncClient, tenant: Tenant
) -> None:
    tenant.node(USD)
    tools = [{"type": "web_search"}]
    for request in (
        body(require_verified=True),
        body({**HELLO, "tools": tools}, require_verified=True),
        body({**HELLO, "model": "no-such-model"}, model="no-such-model"),
    ):
        answer = await http.post("/v1/admissions", json=request)
        error = answer.json()["error"]
        assert (answer.status_code, error["code"]) == (422, "unbounded_request")
        assert error["reasons"]
    tenant.node(USD, strict=True)
    answer = await http.post("/v1/admissions", json=body())
    assert answer.json()["error"]["code"] == "unbounded_request"
    assert tenant.query("SELECT 1 FROM reservations") == []
    assert held(tenant) == 0


async def test_malformed_measurements_are_refused(http: httpx.AsyncClient, tenant: Tenant) -> None:
    tenant.node(USD)
    good = measured().to_json_dict()
    for change, code in (
        ({"v": 2}, "unsupported_contract"),
        ({"prompt": "PROMPT-7f3a"}, "invalid_request"),
        ({"text_bytes": -1}, "invalid_request"),
        ({"text_bytes": 1.5}, "invalid_request"),
        ({"requested": {"service_tier": "PROMPT 7f3a, with text"}}, "invalid_request"),
    ):
        answer = await http.post("/v1/admissions", json=body(measurements=[{**good, **change}]))
        assert (answer.status_code, answer.json()["error"]["code"]) == (422, code), change
        assert "7f3a" not in answer.text
    wrong: dict[str, Any]
    for wrong in (
        {"bound_nano": 5, "bound_quality": "partial"},
        {"measurements": None},
        {"measurements": []},
        {"measurements": [good] * 101},
        {"measurements": [good] * 2, "envelope": True},
        {"measurements": None, "bound_nano": 5, "bound_quality": "partial", "envelope": True},
    ):
        assert (await http.post("/v1/admissions", json=body(**wrong))).status_code == 422
    assert tenant.query("SELECT 1 FROM reservations") == []


async def test_every_answer_names_the_contracts(http: httpx.AsyncClient) -> None:
    for answer in (
        await http.post("/v1/admissions", json={}),
        await http.post("/v1/ingest", content=b"[]"),
        await http.get("/v1/admissions/" + str(uuid.uuid4()), headers={"Authorization": ""}),
    ):
        assert answer.headers["usagegate-contracts"] == "measurement=1, report=1"


# ------------------------------------------------------------------------------ price changes


async def test_no_process_reserves_at_outdated_prices(
    http: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    """The API process below never hears of the activation. The transaction tells it."""
    tenant.node(USD)
    first = (await http.post("/v1/admissions", json=body(envelope=True))).json()
    await set_prices(pool, tenant, 3)
    second = (await http.post("/v1/admissions", json=body(envelope=True))).json()
    assert (first["bound_nano"], second["bound_nano"]) == (70_250, 3 * 70_250)
    assert first["rates"]["prices"] != second["rates"]["prices"]
    rows = tenant.query("SELECT bound_nano, bound_basis FROM reservations ORDER BY created_at")
    assert [(r["bound_nano"], r["bound_basis"]["prices"]) for r in rows] == [
        (70_250, "0.0"),
        (3 * 70_250, "1.0"),
    ]
    policy = await http.post("/v1/failure-policy", json={"tags": {}})
    assert policy.json()["prices"] == second["rates"]["prices"]


async def test_activation_between_computing_and_reserving(
    store: AdmissionStore, pool: Pool, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant.node(USD)
    compute, activated = store.prices.envelope, 0

    async def overtaken(org: uuid.UUID, prices: Prices, m: RequestMeasurement) -> CostEnvelope:
        nonlocal activated
        envelope = await compute(org, prices, m)
        if activated < 2:
            activated += 1
            await set_prices(pool, tenant, 1 + activated, version=activated - 1)
        return envelope

    monkeypatch.setattr(store.prices, "envelope", overtaken)
    request = MeasuredRequest(
        reservation_id=new_reservation_id(),
        logical_call_id=uuid.uuid4(),
        tags={},
        measurements=(measured(),),
        require_verified=False,
        lease_seconds=60,
    )
    result = await store.admit_measured(tenant.org_id, request)
    assert (result.bound_nano, result.prices) == (3 * 70_250, "2.0")
    (row,) = tenant.query("SELECT bound_nano, bound_basis FROM reservations")
    assert (row["bound_nano"], row["bound_basis"]["prices"]) == (3 * 70_250, "2.0")


@pytest.mark.invariant("I1")
async def test_a_replay_answers_with_the_reserved_bound(
    http: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    node = tenant.node(USD)
    request = body()
    await http.post("/v1/admissions", json=request)
    await set_prices(pool, tenant, 3)
    again = (await http.post("/v1/admissions", json=request)).json()
    assert (again["replay"], again["bound_nano"], again["hold_nano"]) == (True, 70_250, 70_250)
    assert tenant.counter(node)["held_nano"] == 70_250
    other = {**HELLO, "max_tokens": 65}
    changed = {**request, "measurements": [measured(other).to_json_dict()]}
    assert (await http.post("/v1/admissions", json=changed)).status_code == 409


async def test_envelopes_belong_to_one_organization(
    http: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    tenant.node(USD)
    await http.post("/v1/admissions", json=body())
    other = Tenant(tenant.database)
    count = "SELECT count(*) AS n FROM cost_envelopes"
    async with pool.connection() as conn, conn.transaction():
        for org, expected in ((tenant.org_id, 1), (other.org_id, 0)):
            await conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(org),))
            row = await (await conn.execute(count)).fetchone()
            assert row is not None
            assert row["n"] == expected


# ------------------------------------------------------------------------------- settlement


def reported(
    holder: Holder, rid: uuid.UUID, usage: dict[str, Any] | None = None, **fields: Any
) -> tuple[Fact, ...]:
    """The facts of a call whose usage is what the provider said, not interpreted."""
    adapter = adapter_for("openai", "chat.completions")
    report = adapter.respond(
        {"model": MODEL, "service_tier": "default", "usage": usage or USAGE, "choices": []}
    )
    fact = ReportFact(
        report=report, model_requested=MODEL, occurred_at=datetime.now(UTC), sdk="test 1"
    )
    intent = new_reservation_id()
    finish: dict[str, Any] = {"outcome": AttemptOutcome.REPORTED, "report": fact, **fields}
    return (
        holder._fact(rid, FactKind.ATTEMPT_INTENT, attempt_no=1, intent_id=intent),
        replace(
            holder._fact(rid, FactKind.ATTEMPT_FINISHED, attempt_no=1, intent_id=intent, **finish),
            sequence=2,
        ),
        replace(holder._fact(rid, FactKind.RESERVATION_SETTLED, attempts=1, tags=()), sequence=3),
    )


@pytest.fixture
def holder(tenant: Tenant, store: AdmissionStore, tmp_path: Path) -> Holder:
    return Holder(tenant, store, Spool.create(tmp_path), at=datetime.now(UTC))


async def _posted(holder: Holder) -> None:
    while await process(holder.pool, holder.tenant.org_id):
        pass


async def test_reported_usage_is_interpreted_priced_and_kept(
    http: httpx.AsyncClient, tenant: Tenant, holder: Holder
) -> None:
    node = tenant.node(USD)
    rid = uuid.UUID((await http.post("/v1/admissions", json=body())).json()["reservation_id"])
    holder.spool.append(*reported(holder, rid))
    _, batch = holder.spool.batch()
    for _ in range(2):  # the acknowledgement of the first delivery was lost
        assert (await http.post("/v1/ingest", content=batch)).status_code == 200
    await _posted(holder)
    counter = tenant.counter(node)
    assert (counter["spent_nano"], counter["held_nano"]) == (CHARGE, 0)
    assert CHARGE == 435_000
    (row,) = tenant.query("SELECT payload FROM event_inbox WHERE kind = 'attempt_finished'")
    assert row["payload"]["outcome"] == "exact"
    assert row["payload"]["usage"]["confirmed"]["input.cache_read.text"] == 200
    assert row["payload"]["report"]["usage"] == USAGE
    assert tenant.audit() == []

    changed = json.loads(batch)
    changed[1]["report"]["usage"]["prompt_tokens"] = 1
    conflict = await http.post("/v1/ingest", content=json.dumps(changed))
    assert conflict.status_code == 409


async def test_unfinished_and_contradictory_reports_are_never_exact(
    http: httpx.AsyncClient, tenant: Tenant, holder: Holder
) -> None:
    node = tenant.node(USD)
    contradiction = {**USAGE, "prompt_tokens_details": {"cached_tokens": 1001}}
    unknown = {**USAGE, "mystery_tokens": 5}
    for usage in (contradiction, unknown):
        answer = await http.post("/v1/admissions", json=body())
        rid = uuid.UUID(answer.json()["reservation_id"])
        holder.spool.append(*reported(holder, rid, usage))
    _, batch = holder.spool.batch()
    assert (await http.post("/v1/ingest", content=batch)).status_code == 200
    await _posted(holder)
    outcomes = tenant.query(
        "SELECT payload->>'outcome' AS o FROM event_inbox WHERE kind='attempt_finished' "
        "ORDER BY local_seq"
    )
    assert [row["o"] for row in outcomes] == ["uncertain", "lower_bound"]
    counter = tenant.counter(node)
    assert counter["held_nano"] + counter["uncertain_nano"] > 0
    assert tenant.audit() == []


async def test_a_client_cannot_decide_what_its_report_proves(
    http: httpx.AsyncClient, tenant: Tenant, holder: Holder
) -> None:
    tenant.node(USD)
    rid = uuid.UUID((await http.post("/v1/admissions", json=body())).json()["reservation_id"])
    holder.spool.append(*reported(holder, rid))
    _, batch = holder.spool.batch()
    facts = json.loads(batch)
    facts[1]["outcome"] = "exact"
    assert (await http.post("/v1/ingest", content=json.dumps(facts))).status_code == 422
    assert tenant.query("SELECT 1 FROM event_inbox") == []


async def test_a_batch_is_never_priced_at_outdated_prices(
    tenant: Tenant, pool: Pool, holder: Holder, http: httpx.AsyncClient
) -> None:
    tenant.node(USD)
    book, who = PriceBook(pool), principal(tenant)
    for version, factor in enumerate((1, 3)):
        answer = await http.post("/v1/admissions", json=body())
        rid = uuid.UUID(answer.json()["reservation_id"])
        holder.spool.append(*reported(holder, rid))
        end, batch = holder.spool.batch()
        await ingest(pool, who, batch, book=book)
        holder.spool.acknowledge(end)
        if version == 0:
            await set_prices(pool, tenant, 3)
        rows = tenant.query(
            "SELECT priced->>'settled_nano' AS n FROM event_inbox WHERE priced IS NOT NULL "
            "ORDER BY received_at DESC, local_seq DESC LIMIT 1"
        )
        assert int(rows[0]["n"]) == factor * CHARGE


# ---------------------------------------------------------------------------- client leases


@pytest.mark.invariant("LS1")
async def test_an_offline_call_records_what_its_bound_was_computed_from(
    http: httpx.AsyncClient, tenant: Tenant, holder: Holder
) -> None:
    node = tenant.node(USD)
    lease_policy(tenant, node, USD // 10)
    rates = (await http.post("/v1/admissions", json=body(envelope=True))).json()["rates"]
    envelope = CostEnvelope.from_json_dict(rates["envelope"])
    lease = await holder.grant()
    bound = bound_measurement(envelope, measured())
    call = OfflineCall(
        logical_call_id=uuid.uuid4(),
        bound_nano=bound.hold_nano,
        bound_quality=bound.quality,
        provider="openai",
        api="chat.completions",
        model=MODEL,
        lease_seconds=60,
        measurement=measured(),
        envelope_id=envelope.envelope_id,
    )
    rid = new_reservation_id()
    debit = holder._fact(
        rid, FactKind.LEASE_DEBIT, call=call, tags=(), lease_id=lease.lease_id, lease_seq=1
    )
    holder.spool.append(debit, *reported(holder, rid))
    await holder.ship()
    await _posted(holder)
    (row,) = tenant.query(
        "SELECT bound_nano, bound_basis FROM reservations WHERE reservation_id = %s", rid
    )
    assert row["bound_nano"] == HELLO_BOUND
    assert row["bound_basis"] == {
        "measurement": measured().to_json_dict(),
        "envelope_id": envelope.envelope_id,
    }
    assert tenant.counter(node)["spent_nano"] == CHARGE
    assert tenant.audit() == []
