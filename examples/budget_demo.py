import argparse
import os
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import openai

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "packages" / "usagegate-server" / "tests"))
os.environ.setdefault("no_proxy", "*")

from testing.fake_provider import FakeProvider, Step  # noqa: E402
from testing.stack import LocalStack  # noqa: E402

import usagegate  # noqa: E402
from usagegate_core.money import (  # noqa: E402
    NanoUSD,
    format_usd,
    round_settlement,
    sum_nano,
)
from usagegate_core.pricing import builtin_catalog_for  # noqa: E402
from usagegate_core.pricing.engine import BillableUsage, CatalogStack, PricingContext  # noqa: E402

# The $10 concurrent budget demonstration (M6). Everything is real except the provider:
# the public SDK drives the official openai SDK against the wire-compatible fake provider
# (no paid calls); admission and ingestion run in the real usagegate-server process on a
# throwaway local PostgreSQL cluster; the real poster settles the ledger.
#
#   uv run python examples/budget_demo.py --threads 32 --calls 300 --rate 30
#
# Calls arrive at a steady rate (not as one burst), take 300 ms at the "provider", and the
# deployed settlement worker runs alongside, so unused holds return to the budget while
# traffic continues: spend converges on the $10 cap instead of stopping at the first wave
# of holds.
#
# Budget tree: org $10.00, with teams "search" and "support" capped at $6.00 each (the team
# caps add up to more than the org cap: the org constraint must still hold).

USD = 10**9
MODEL = "gpt-4o"
REQUEST: dict[str, Any] = {
    "model": MODEL,
    "messages": [{"role": "user", "content": "Write a long report."}],
    "max_tokens": 20_000,
}


def provider_bill(fake: FakeProvider) -> NanoUSD:
    stack = CatalogStack(builtin_catalog_for("openai"))
    at = datetime.now(UTC)
    amounts = []
    for line in fake.billing:
        if line.billed:
            usage = BillableUsage.of(
                {"input.text": line.input_tokens, "output.text": line.output_tokens}
            )
            context = PricingContext.of("openai", MODEL, at, {"service_tier": "default"})
            amounts.append(round_settlement(stack.price(usage, context).exact_total).rounded)
    return sum_nano(amounts)


def report(
    stack: LocalStack,
    *,
    org: uuid.UUID,
    root: uuid.UUID,
    teams: dict[str, uuid.UUID],
    fake: FakeProvider,
    outcomes: Counter[str],
    bound_nano: int,
) -> int:
    """Print the outcome and check it: ledger == provider bill, caps held, no residue."""
    differences = stack.post_all(org)
    bill = provider_bill(fake)
    org_counter = stack.counter(org, root)
    total = sum(outcomes.values())
    print(f"\n{total} calls: {outcomes['admitted']} admitted, {outcomes['denied']} denied")
    print(f"provider bill (fake provider's own log): {format_usd(bill, 6)}")
    for name, node in [("org", root), *teams.items()]:
        c = stack.counter(org, node)
        print(
            f"{name:>8}: limit {format_usd(NanoUSD(int(c['limit_nano'])))}  "
            f"spent {format_usd(NanoUSD(int(c['spent_nano'])), 6)}  "
            f"held {c['held_nano']}  uncertain {c['uncertain_nano']}"
        )
    headroom = 10 * USD - int(org_counter["spent_nano"])
    print(
        f"unused org headroom: {format_usd(NanoUSD(headroom), 6)} "
        f"({'less' if headroom < bound_nano else 'MORE'} than one call's bound)"
    )
    ok = (
        not differences
        and int(org_counter["spent_nano"]) == bill.nanos
        and int(org_counter["spent_nano"]) <= 10 * USD
        and org_counter["held_nano"] == 0
        and all(int(stack.counter(org, n)["spent_nano"]) <= 6 * USD for n in teams.values())
    )
    verdict = "PASS" if ok else "FAIL"
    print(f"\nledger == provider bill, org <= $10, teams <= $6, no residue: {verdict}")
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="UsageGate $10 concurrent budget demo")
    parser.add_argument("--threads", type=int, default=32)
    parser.add_argument("--calls", type=int, default=300, help="total guarded calls")
    parser.add_argument("--rate", type=float, default=30.0, help="call arrivals per second")
    args = parser.parse_args(argv)

    from pg_harness import create_database, start_cluster  # noqa: PLC0415

    print("starting PostgreSQL and usagegate-server ...")
    cluster = start_cluster()
    stack = LocalStack(create_database(cluster))
    stack.start()
    try:
        org = stack.create_org()
        key = stack.issue_key(org)
        root = stack.create_node(org, 10 * USD, name="org")
        teams = {
            team: stack.create_node(org, 6 * USD, parent=root, selector={"team": team}, name=team)
            for team in ("search", "support")
        }
        # Realistic long outputs: each call actually costs ~75% of its admission bound, and
        # takes 300 ms, so the settlement worker releases unused holds while calls run.
        fake = FakeProvider(default=Step(output_tokens=15_000, delay=0.3))
        stack.start_worker()
        sdk = openai.OpenAI(
            api_key="unused",
            base_url="http://fake-provider/v1",
            http_client=httpx2.Client(transport=fake.transport(httpx2)),
        )
        outcomes: Counter[str] = Counter()
        lock = threading.Lock()
        with (
            tempfile.TemporaryDirectory() as spool,
            usagegate.Client(server_url=stack.url, api_key=key, spool_dir=spool) as ug,
        ):
            bound = ug.quote("openai", "chat.completions", REQUEST)
            print(
                f"bound per call: {format_usd(NanoUSD(bound.hold_nano), 4)} ({bound.quality.value})"
            )
            queue = list(reversed(range(args.calls)))
            start = time.monotonic()

            def worker() -> None:
                while True:
                    with lock:
                        if not queue:
                            return
                        n = queue.pop()
                    time.sleep(max(0.0, start + n / args.rate - time.monotonic()))
                    team = "search" if n % 2 else "support"
                    try:
                        ug.openai.chat(sdk, tags={"team": team}, **REQUEST)
                        result = "admitted"
                    except usagegate.BudgetExceeded:
                        result = "denied"
                    with lock:
                        outcomes[result] += 1

            threads = [threading.Thread(target=worker) for _ in range(args.threads)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            ug.flush(60)
        stack.stop_worker()  # the report runs the poster to idle itself
        return report(
            stack,
            org=org,
            root=root,
            teams=teams,
            fake=fake,
            outcomes=outcomes,
            bound_nano=bound.hold_nano,
        )
    finally:
        stack.stop()
        cluster.stop()


if __name__ == "__main__":
    raise SystemExit(main())
