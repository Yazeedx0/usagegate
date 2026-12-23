import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx2
import openai
import uvicorn

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO), str(REPO / "packages" / "usagegate-server" / "tests")]
os.environ.setdefault("no_proxy", "*")

from pg_harness import create_database, start_cluster  # noqa: E402
from testing.fake_provider import FakeProvider, Step  # noqa: E402
from testing.partition import Link, PartitionableProxy  # noqa: E402
from testing.stack import LocalStack  # noqa: E402

import usagegate  # noqa: E402
from usagegate_core.money import round_settlement, sum_nano  # noqa: E402
from usagegate_core.pricing import BillableUsage, PricingContext, builtin_catalog_for  # noqa: E402
from usagegate_core.pricing.engine import CatalogStack  # noqa: E402

# B6: network partitions on each link, under each failure policy.
#
# Each policy has its own organization, budget and SDK processes; all three run at once against
# one API, so every cell sees the same partition. Demand is well above the budget. The provider
# keeps its own billing log: overshoot is that bill against the limit, not what UsageGate says.

POLICIES = ("fail_closed", "client_lease", "fail_open")
LINKS = {
    "app-api": Link.DOWN,
    "api-db": Link.DOWN,
    "app-provider": Link.NO_REPLIES,  # billed, but the application never learns of it
}
CHAT: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 64,
}


def worker(argv: list[str]) -> None:
    """One SDK process: paced guarded calls until told to stop; one JSON line of counts."""
    url, provider, spool, rate = argv
    counts: dict[str, dict[str, int]] = {}
    phase = ["before"]
    stop = threading.Event()

    def control() -> None:
        for line in sys.stdin:
            phase[0] = line.strip()
        stop.set()

    threading.Thread(target=control, daemon=True).start()
    ug = usagegate.Client(
        server_url=url,
        api_key=os.environ["USAGEGATE_KEY"],
        spool_dir=spool,
        admission_timeout=1.0,
        client_leases=True,
        fail_open=True,
    )
    sdk = openai.OpenAI(
        api_key="k", base_url=provider, http_client=httpx2.Client(timeout=1.0), max_retries=0
    )
    period = 1 / float(rate)
    due = time.monotonic()
    while not stop.is_set():
        name = phase[0]
        try:
            ug.openai.chat(sdk, **CHAT)
            result = "served"
        except usagegate.BudgetExceeded:
            result = "denied"
        except usagegate.EnforcementUnavailable:
            result = "refused_unavailable"
        except openai.APIError:
            result = "provider_error"
        bucket = counts.setdefault(name, {})
        bucket[result] = bucket.get(result, 0) + 1
        due = max(due + period, time.monotonic() - period)
        stop.wait(max(0.0, due - time.monotonic()))
    status = ug.enforcement_status()
    ug.close()
    left = [p.name for p in Path(spool).glob("*.sqlite3")]
    print(
        json.dumps({"counts": counts, "unenforced": status.unenforced_calls, "unshipped": left}),
        flush=True,
    )


@dataclass
class Tenant:
    policy: str
    org: uuid.UUID
    node: uuid.UUID
    limit: int
    provider: FakeProvider
    proxy: PartitionableProxy
    processes: list[subprocess.Popen[str]] = field(default_factory=list)
    stranded: list[int] = field(default_factory=list)

    def say(self, phase: str) -> None:
        for process in self.processes:
            if process.stdin is not None:
                process.stdin.write(phase + "\n")
                process.stdin.flush()

    def finish(self) -> None:
        for process in self.processes:
            if process.stdin is not None:
                process.stdin.close()

    def results(self) -> list[dict[str, Any]]:
        outputs = []
        for process in self.processes:
            if process.stdout is not None:
                outputs.append(json.loads(process.stdout.read()))
            process.wait(60)
        return outputs


def bill(provider: FakeProvider) -> int:
    """The provider's own log, priced independently of UsageGate."""
    stack = CatalogStack(builtin_catalog_for("openai"))
    context = PricingContext.of(
        "openai", CHAT["model"], datetime.now(UTC), {"service_tier": "default"}
    )
    amounts = [
        round_settlement(
            stack.price(
                BillableUsage.of(
                    {"input.text": line.input_tokens, "output.text": line.output_tokens}
                ),
                context,
            ).exact_total
        ).rounded
        for line in provider.billing
        if line.billed
    ]
    return sum_nano(amounts).nanos


def serve(app: Any) -> int:
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="error", interface="asgi3", lifespan="off"
        )
    )
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    port: int = server.servers[0].sockets[0].getsockname()[1]
    return port


def through(dsn: str, port: int) -> str:
    parts = urlsplit(dsn)
    credentials = parts.netloc.rsplit("@", 1)[0]
    return urlunsplit(parts._replace(netloc=f"{credentials}@127.0.0.1:{port}"))


def lease_stranded(stack: LocalStack, org: uuid.UUID) -> int:
    """Capacity reserved by leases that nobody else can use at this moment."""
    row = stack.query(
        org,
        "SELECT coalesce(sum(CASE WHEN state='HELD' THEN hold_nano "
        "ELSE uncertain_nano+provisional_nano END),0)::bigint AS n "
        "FROM reservations WHERE kind='client_lease'",
    )[0]
    return int(row["n"])


def start_tenant(
    stack: LocalStack,
    policy: str,
    args: argparse.Namespace,
    *,
    spools: Path,
    api_port: int,
    bound: int,
) -> Tenant:
    demand = args.processes * args.rate * (2 * args.margin + args.partition)
    limit = int(args.budget_share * demand) * bound
    org = stack.create_org()
    node = stack.create_node(org, limit, name="root")
    leased = policy == "client_lease"
    stack.set_failure_policy(
        org,
        node,
        policy,
        amount=max(limit // (4 * args.processes), 2 * bound) if leased else None,
        ttl=args.lease_ttl if leased else None,
        percent=50 if leased else None,
    )
    fake = FakeProvider(default=Step(output_tokens=40))
    proxy = PartitionableProxy("127.0.0.1", serve(fake.asgi))
    tenant = Tenant(policy, org, node, limit, fake, proxy)
    for number in range(args.processes):
        tenant.processes.append(
            subprocess.Popen(  # noqa: S603 - fixed argv
                [sys.executable, __file__, "--worker", f"http://127.0.0.1:{api_port}",
                 f"http://127.0.0.1:{proxy.port}/v1", str(spools / policy / str(number)),
                 str(args.rate)],
                env={**os.environ, "USAGEGATE_KEY": stack.issue_key(org)},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        )  # fmt: skip
    return tenant


def partition(
    stack: LocalStack,
    link: str,
    tenants: list[Tenant],
    cut: list[PartitionableProxy],
    seconds: float,
) -> dict[str, int]:
    """Cut the link for ``seconds``; what each provider billed meanwhile."""
    for tenant in tenants:
        tenant.say("during")
    for proxy in cut:
        proxy.set(LINKS[link])
    before = {t.policy: bill(t.provider) for t in tenants}
    ends = time.monotonic() + seconds
    while time.monotonic() < ends:
        for tenant in tenants:
            tenant.stranded.append(lease_stranded(stack, tenant.org))
        time.sleep(1)
    during = {t.policy: bill(t.provider) - before[t.policy] for t in tenants}
    for proxy in cut:
        proxy.set(Link.UP)
    for tenant in tenants:
        tenant.say("after")
    return during


def scenario(link: str, args: argparse.Namespace, tmp: Path) -> list[dict[str, Any]]:
    cluster = start_cluster()
    database = create_database(cluster)
    db_proxy = PartitionableProxy("127.0.0.1", urlsplit(database.app_dsn).port or 5432)
    stack = LocalStack(database, api_dsn=through(database.app_dsn, db_proxy.port))
    stack.start()
    stack.start_worker()
    api_proxy = PartitionableProxy("127.0.0.1", int(stack.url.rsplit(":", 1)[1]))
    probe = usagegate.Client(server_url=stack.url, api_key="k", spool_dir=tmp / "p", ship=False)
    bound = probe.quote("openai", "chat.completions", CHAT).hold_nano
    probe.close()
    tenants: list[Tenant] = []
    try:
        for policy in POLICIES:
            tenant = start_tenant(
                stack, policy, args, spools=tmp / link, api_port=api_proxy.port, bound=bound
            )
            tenants.append(tenant)
        time.sleep(args.margin)
        cut = {"app-api": [api_proxy], "api-db": [db_proxy]}.get(link, [t.proxy for t in tenants])
        during = partition(stack, link, tenants, cut, args.partition)
        time.sleep(args.margin)
        for tenant in tenants:
            tenant.finish()
        return [report(stack, link, t, bound, during[t.policy]) for t in tenants]
    finally:
        for tenant in tenants:
            for process in tenant.processes:
                process.kill()
        stack.stop()
        cluster.stop()


def report(stack: LocalStack, link: str, tenant: Tenant, bound: int, during: int) -> dict[str, Any]:
    outputs = tenant.results()
    stack.stop_worker()
    differences = stack.post_all(tenant.org)
    stack.start_worker()
    counter = stack.counter(tenant.org, tenant.node)
    counts: dict[str, dict[str, int]] = {}
    for output in outputs:
        for phase, results in output["counts"].items():
            for result, n in results.items():
                bucket = counts.setdefault(phase, {})
                bucket[result] = bucket.get(result, 0) + n
    billed = bill(tenant.provider)
    counted = counter["spent_nano"] + counter["uncertain_nano"] + counter["held_nano"]
    alerts = stack.query(
        tenant.org, "SELECT kind,count(*)::int AS n FROM alert_outbox GROUP BY 1 ORDER BY 1"
    )
    return {
        "link": link,
        "policy": tenant.policy,
        "limit_nano": tenant.limit,
        "bound_nano": bound,
        "provider_bill_nano": billed,
        "billed_during_partition_nano": during,
        "overshoot_nano": max(0, billed - tenant.limit),
        "counted_nano": counted,
        "counted_over_limit_nano": max(0, counted - tenant.limit),
        "spent_nano": counter["spent_nano"],
        "uncertain_nano": counter["uncertain_nano"],
        "held_nano": counter["held_nano"],
        "uncounted_nano": max(0, billed - counted),
        "stranded_lease_capacity_max_nano": max(tenant.stranded, default=0),
        "calls": counts,
        "unenforced_calls": sum(output["unenforced"] for output in outputs),
        "unshipped_spools": sum(len(output["unshipped"]) for output in outputs),
        "audit_differences": len(differences),
        "alerts": {row["kind"]: row["n"] for row in alerts},
    }


def passed(cell: dict[str, Any]) -> bool:
    """fail_open has no overshoot criterion; every policy must count what was billed."""
    exact = (
        cell["provider_bill_nano"] > 0
        and cell["audit_differences"] == 0
        and cell["uncounted_nano"] == 0
    )
    return bool(exact and (cell["policy"] == "fail_open" or cell["overshoot_nano"] == 0))


def main() -> int:
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2:])
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--partition", type=float, default=600.0, help="seconds per partition")
    parser.add_argument("--margin", type=float, default=30.0, help="seconds before and after")
    parser.add_argument("--processes", type=int, default=4, help="SDK processes per policy")
    parser.add_argument("--rate", type=float, default=5.0, help="calls per second per process")
    parser.add_argument("--budget-share", type=float, default=0.2, help="budget / (calls x bound)")
    parser.add_argument("--lease-ttl", type=int, default=900)
    parser.add_argument("--links", nargs="+", default=list(LINKS), choices=list(LINKS))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    cells: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for link in args.links:
            cells += scenario(link, args, Path(tmp))
            for cell in cells[-len(POLICIES) :]:
                print(json.dumps({"pass": passed(cell), **cell}), flush=True)
    result = {
        "benchmark": "B6",
        "at": datetime.now(UTC).isoformat(),
        "host": f"{platform.platform()} {platform.machine()} cpus={os.cpu_count()}",
        "python": platform.python_version(),
        "parameters": {k: v for k, v in vars(args).items() if k != "output"},
        "cells": cells,
        "passed": all(passed(cell) for cell in cells),
    }
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
