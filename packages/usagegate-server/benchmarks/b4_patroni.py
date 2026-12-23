import argparse
import asyncio
import json
import platform
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import httpx
import psycopg
from b4_failover import (
    BOUND,
    Load,
    Round,
    new_org,
    present,
    settle_and_classify,
    sh,
    summarize,
)
from pg_harness import Cluster, Database, create_database

from usagegate_server.admission import AdmissionStore
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.topology import Topology

# B4 with a real failover manager. In b4_failover.py the script decides when to promote; here
# three Patroni hosts and etcd do, so failure detection is part of the measured pause and the
# old primary is fenced by Patroni alone.
#
# Every host is a container with two networks: "cluster" (etcd, replication) and "clients"
# (published ports). Taking a host out of "cluster" is a network partition in which clients can
# still reach the old primary.
#
#   kill       SIGKILL the primary's host. Afterwards it starts again and joins as a standby.
#   partition  The primary loses etcd and both standbys. Patroni must demote it by itself.
#   frozen     Patroni on the primary stops running (SIGSTOP) while PostgreSQL continues. Only a
#              hardware watchdog could fence this primary, and containers have none: this is
#              assumption S3 violated on purpose.

IMAGE = "usagegate-test-patroni:local"
ETCD = "quay.io/coreos/etcd:v3.5.21"
CONTEXT = Path(__file__).resolve().parents[3] / "testing/patroni"
WAIT_S = 180.0
T = TypeVar("T")


@dataclass(frozen=True)
class Host:
    name: str
    port: int
    api: int


class Patroni:
    def __init__(self, *, synchronous: bool, ttl: int, loop_wait: int, retry_timeout: int) -> None:
        self.synchronous = synchronous
        self.tag = f"ug-patroni-{secrets.token_hex(3)}"
        self.password = secrets.token_hex(16)
        self.hosts: list[Host] = []
        sh("docker", "build", "-q", "-t", IMAGE, str(CONTEXT))
        try:
            sh("docker", "network", "create", f"{self.tag}-cluster")
            sh("docker", "network", "create", f"{self.tag}-clients")
            sh("docker", "run", "-d", "--name", f"{self.tag}-etcd",
               "--network", f"{self.tag}-cluster", "--network-alias", "etcd.cluster", ETCD,
               "etcd", "--listen-client-urls=http://0.0.0.0:2379",
               "--advertise-client-urls=http://etcd.cluster:2379")  # fmt: skip
            self.hosts = [self._run(number) for number in (1, 2, 3)]
            self.primary = self._until(self._leader, "no leader")
            settings = {
                "ttl": ttl,
                "loop_wait": loop_wait,
                "retry_timeout": retry_timeout,
                "synchronous_mode": synchronous,
                "synchronous_mode_strict": synchronous,
            }
            httpx.patch(f"http://127.0.0.1:{self.primary.api}/config", json=settings,
                        timeout=10).raise_for_status()  # fmt: skip
            self.wait_healthy()
        except BaseException:
            self.stop()
            raise

    def _run(self, number: int) -> Host:
        name, address = f"{self.tag}-pg{number}", f"pg{number}.cluster"
        environment = {
            "PATRONI_NAME": f"pg{number}",
            "PATRONI_ETCD3_HOSTS": "etcd.cluster:2379",
            "PATRONI_RESTAPI_CONNECT_ADDRESS": f"{address}:8008",
            "PATRONI_POSTGRESQL_CONNECT_ADDRESS": f"{address}:5432",
            "PATRONI_SUPERUSER_USERNAME": "postgres",
            "PATRONI_SUPERUSER_PASSWORD": self.password,
            "PATRONI_REPLICATION_USERNAME": "replicator",
            "PATRONI_REPLICATION_PASSWORD": self.password,
        }
        variables = [part for k, v in environment.items() for part in ("-e", f"{k}={v}")]
        sh("docker", "create", "--init", "--name", name, "--network", f"{self.tag}-clients",
           "-p", "127.0.0.1::5432", "-p", "127.0.0.1::8008", *variables, IMAGE)  # fmt: skip
        self._join(name, address)
        sh("docker", "start", name)
        return self._ports(name)

    def _join(self, name: str, address: str) -> None:
        # The address resolves only in this network, so a partition also cuts replication.
        sh("docker", "network", "connect", "--alias", address, f"{self.tag}-cluster", name)

    @staticmethod
    def _ports(name: str) -> Host:
        postgres, api = (
            int(sh("docker", "port", name, port).splitlines()[0].rsplit(":", 1)[1])
            for port in ("5432/tcp", "8008/tcp")
        )
        return Host(name, postgres, api)

    @staticmethod
    def _until(probe: Callable[[], T | None], failure: str) -> T:
        deadline = time.monotonic() + WAIT_S
        while (found := probe()) is None:
            if time.monotonic() > deadline:
                raise RuntimeError(failure)
            time.sleep(0.1)
        return found

    def _leader(self, *, ignoring: str = "") -> Host | None:
        for host in self.hosts:
            if host.name == ignoring:
                continue
            try:
                if httpx.get(f"http://127.0.0.1:{host.api}/primary", timeout=2).status_code == 200:
                    return host
            except httpx.TransportError:
                continue
        return None

    def wait_new_primary(self) -> None:
        old = self.primary.name
        self.primary = self._until(lambda: self._leader(ignoring=old), "nobody was promoted")

    def wait_demoted(self, host: Host) -> None:
        def demoted() -> bool | None:
            row = None
            with suppress(psycopg.OperationalError), self.admin(host) as conn:
                row = conn.execute("SELECT pg_is_in_recovery()").fetchone()
            return True if row == (True,) else None

        self._until(demoted, "the old primary was not demoted")

    def wait_healthy(self) -> None:
        def healthy() -> bool | None:
            members = httpx.get(
                f"http://127.0.0.1:{self.primary.api}/cluster", timeout=5
            ).json()["members"]  # fmt: skip
            standbys = [m for m in members if m["role"] != "leader"]
            synchronous = any(m["role"] == "sync_standby" for m in standbys)
            streaming = all(m["state"] == "streaming" and m.get("lag") == 0 for m in standbys)
            ok = len(standbys) == 2 and streaming and synchronous is self.synchronous
            return ok or None

        self._until(healthy, "the cluster did not become healthy")

    def fail(self, scenario: str) -> None:
        name = self.primary.name
        if scenario == "kill":
            sh("docker", "kill", name)
        elif scenario == "partition":
            sh("docker", "network", "disconnect", f"{self.tag}-cluster", name)
        else:
            self._signal(name, "STOP")

    def repair(self, scenario: str, old: Host) -> None:
        if scenario == "kill":
            sh("docker", "start", old.name)
            fresh = self._ports(old.name)  # published ports may change on a restart
            self.hosts = [fresh if host.name == old.name else host for host in self.hosts]
        elif scenario == "partition":
            self._join(old.name, f"{old.name.removeprefix(self.tag + '-')}.cluster")
        else:
            self._signal(old.name, "CONT")

    @staticmethod
    def _signal(name: str, signal: str) -> None:
        sh("docker", "exec", name, "sh", "-c",
           f"kill -{signal} $(grep -l '^/opt/patroni/bin/python' /proc/[0-9]*/cmdline "
           "| cut -d/ -f3)")  # fmt: skip

    @contextmanager
    def admin(self, node: Host, db: str = "postgres") -> Iterator[psycopg.Connection[Any]]:
        dsn = f"postgresql://postgres:{self.password}@127.0.0.1:{node.port}/{db}"
        with psycopg.connect(dsn, autocommit=True, connect_timeout=3) as conn:
            yield conn

    def multi_host(self, user: str, password: str, db: str) -> str:
        """All hosts, the current primary first (as an operator would configure them)."""
        ordered = sorted(self.hosts, key=lambda host: host.name != self.primary.name)
        hosts = ",".join(f"127.0.0.1:{host.port}" for host in ordered)
        return f"postgresql://{user}:{password}@{hosts}/{db}?connect_timeout=2"

    def stop(self) -> None:
        for name in (*(f"{self.tag}-pg{n}" for n in (1, 2, 3)), f"{self.tag}-etcd"):
            sh("docker", "rm", "-f", "-v", name, check=False)
        for network in ("cluster", "clients"):
            sh("docker", "network", "rm", f"{self.tag}-{network}", check=False)


async def one_round(
    cluster: Patroni, database: Database, scenario: str, args: argparse.Namespace
) -> Round:
    # As in b4_failover.py the budget runs out soon after the event, so that capacity granted a
    # second time shows up as overshoot. A frozen primary goes on admitting until its successor
    # is promoted; there the budget must not run out first.
    seconds = args.before + 1.0 if scenario != "frozen" else 1000.0
    budget = int(args.rate * seconds)
    org = new_org(cluster, database, budget)
    topology = Topology()
    pool = create_pool(
        PoolSettings(
            conninfo=cluster.multi_host("usagegate_app", database.passwords.app, database.name),
            min_size=4, max_size=args.workers, acquire_timeout_s=2,
        ),
        configure=topology.configure,
    )  # fmt: skip
    await pool.open(wait=True)
    store = AdmissionStore(pool, topology=topology, commit_timeout_s=args.commit_timeout)
    load = Load(store, org, args.rate, args.workers)
    old = cluster.primary
    load.start()
    try:
        await asyncio.sleep(args.before)
        event = time.monotonic()
        await asyncio.to_thread(cluster.fail, scenario)
        await asyncio.to_thread(cluster.wait_new_primary)
        promoted = recovering = time.monotonic()
        if scenario == "frozen":  # two primaries, until an operator ends it
            await asyncio.sleep(args.unfenced)
            await asyncio.to_thread(cluster.repair, scenario, old)
            await asyncio.to_thread(cluster.wait_demoted, old)
            recovering = time.monotonic()
        deadline = recovering + 120
        while not any(a.acked > recovering for a in load.acks) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await asyncio.sleep(args.after)
    finally:
        await load.stop()
        await pool.close()
    if scenario != "frozen":
        await asyncio.to_thread(cluster.repair, scenario, old)
    await asyncio.to_thread(cluster.wait_healthy)
    rebuilt = time.monotonic()
    acked = {a.reservation_id for a in load.acks}
    lost = acked - present(cluster, database, org)
    flagged, charged = await settle_and_classify(cluster, database, org, load.acks)
    after = {a.reservation_id for a in load.acks if a.started >= event}
    # Two primaries can both answer, so the longest gap is looked for from the promotion on.
    pause_from = promoted if scenario == "frozen" else event
    return Round(
        mode="sync" if cluster.synchronous else "async",
        scenario=scenario,
        acked=len(acked),
        lost=len(lost),
        lost_after_isolation=len(lost & after),
        unresolved=load.unresolved,
        overshoot_nano=max(0, (len(acked) - budget) * BOUND),
        pause_s=load.pause_around(pause_from),
        promotion_s=promoted - event,
        rebuild_s=rebuilt - promoted,
        flagged=len(flagged),
        flagged_not_lost=len(flagged - lost),
        lost_not_flagged=len(lost - flagged),
        d_charged_nano=charged,
        errors=dict(load.errors),
    )


async def run(args: argparse.Namespace) -> dict[str, Any]:
    rounds: list[Round] = []
    for mode in args.modes:
        cluster = await asyncio.to_thread(
            Patroni,
            synchronous=mode == "sync",
            ttl=args.ttl,
            loop_wait=args.loop_wait,
            retry_timeout=args.retry_timeout,
        )
        try:
            with cluster.admin(cluster.primary) as conn:
                admin_dsn = f"postgresql://postgres:{cluster.password}@127.0.0.1:{conn.info.port}"
            database = create_database(Cluster(admin_dsn=admin_dsn + "/postgres"))
            await asyncio.to_thread(cluster.wait_healthy)
            for scenario in args.scenarios:
                for index in range(args.rounds):
                    result = await one_round(cluster, database, scenario, args)
                    rounds.append(result)
                    if args.out:  # a long series must not lose its finished rounds
                        partial = args.out.with_suffix(".partial.json")
                        partial.write_text(json.dumps([asdict(r) for r in rounds], indent=2))
                    print(f"{mode} {scenario} #{index + 1}: {json.dumps(asdict(result))}",
                          flush=True)  # fmt: skip
        finally:
            await asyncio.to_thread(cluster.stop)
    return {
        "benchmark": "B4 with Patroni",
        "at": datetime.now(UTC).isoformat(),
        "environment": {
            "machine": platform.machine(),
            "system": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "patroni": sh("docker", "run", "--rm", IMAGE, "--version", check=False),
            "etcd": ETCD,
            "docker": sh("docker", "version", "--format", "{{.Server.Version}}", check=False),
        },
        "config": {k: v for k, v in vars(args).items() if k != "out"},
        "summary": summarize(rounds),
        "rounds": [asdict(r) for r in rounds],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=5, help="per mode and scenario")
    parser.add_argument("--rate", type=float, default=200.0, help="admissions/s")
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--before", type=float, default=3.0, help="load seconds before event")
    parser.add_argument("--after", type=float, default=1.0, help="load seconds after recovery")
    parser.add_argument("--unfenced", type=float, default=10.0,
                        help="seconds with two primaries in the frozen scenario")  # fmt: skip
    parser.add_argument("--commit-timeout", type=float, default=2.0)
    parser.add_argument("--ttl", type=int, default=20)
    parser.add_argument("--loop-wait", type=int, default=5)
    parser.add_argument("--retry-timeout", type=int, default=5)
    parser.add_argument("--modes", nargs="+", choices=("sync", "async"), default=["sync", "async"])
    parser.add_argument("--scenarios", nargs="+", choices=("kill", "partition", "frozen"),
                        default=["kill", "partition", "frozen"])  # fmt: skip
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = asyncio.run(run(args))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2, default=str) + "\n")
        args.out.with_suffix(".partial.json").unlink(missing_ok=True)
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
