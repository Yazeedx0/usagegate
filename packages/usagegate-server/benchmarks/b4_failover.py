import argparse
import asyncio
import itertools
import json
import platform
import secrets
import statistics
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import psycopg

TESTS = Path(__file__).resolve().parents[1] / "tests"
sys.path.insert(0, str(TESTS))

from builders import admission, settlement_facts  # noqa: E402
from pg_harness import Cluster, Database, create_database  # noqa: E402

from usagegate_core.admission import Decision, new_reservation_id  # noqa: E402
from usagegate_server.admission import AdmissionStore  # noqa: E402
from usagegate_server.api import create_app  # noqa: E402
from usagegate_server.auth import Authenticator, Scope, issue_key  # noqa: E402
from usagegate_server.db.errors import (  # noqa: E402
    OutcomeUnknownError,
    TransientStoreError,
)
from usagegate_server.db.pool import PoolSettings, create_pool  # noqa: E402
from usagegate_server.topology import Topology  # noqa: E402
from usagegate_server.worker import worker  # noqa: E402

# B4: store failover under admission load.
#
# Two PostgreSQL 17 containers on a private Docker network: a primary and a streaming
# standby built with pg_basebackup. The load is the production admission path (AdmissionStore
# with Topology, commit timeout and S4 checks, a pool on a multi-host conninfo with
# target_session_attrs=read-write); every request that fails transiently is re-sent with the
# SAME reservation id, as the SDK does, until it is acknowledged.
#
#   kill   SIGKILL the primary's container (a machine crash), promote the standby with
#          pg_promote(), rebuild a standby from the new primary. The failover manager is this
#          script: detection time is 0, so the pause measured is UsageGate's plus promotion
#          plus (sync mode, two nodes) the standby rebuild, not an HA manager's detection TTL.
#   stale  Isolate the standby from the primary (replication stopped) and promote it while
#          the old primary keeps running and reachable by the clients ("unfenced"), or after
#          fencing it (read-only + its client sessions terminated).
#
# Every acknowledged ADMITTED decision is a call the client dispatched. After each round the
# acknowledged ids are compared with the surviving primary (lost = acknowledged, absent),
# settlement facts are ingested for every acknowledged call (as the clients' spools would) and
# the real poster runs: every lost admission must surface as an orphan flagged failover_loss,
# and nothing else may be flagged. D is the charged amount of those orphans.

IMAGE = "postgres:17-alpine"
PG_ARGS = (
    "-c wal_level=replica -c max_wal_senders=10 -c hot_standby=on -c fsync=on "
    "-c synchronous_commit=on -c wal_keep_size=256MB -c max_connections=200"
)
BOUND = 1_000_000  # nano-USD per admission (a 1000-token Gemini call is charged 300,000)
READY_TIMEOUT_S = 60.0


def sh(*args: str, check: bool = True) -> str:
    done = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    if check and done.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])}...: {done.stderr.strip()}")
    return done.stdout.strip()


@dataclass
class Node:
    name: str
    port: int


class Servers(Protocol):
    """What the load and the checks need from a cluster, whoever manages its failover."""

    @property
    def primary(self) -> Any: ...

    def admin(
        self, node: Any, db: str = ...
    ) -> AbstractContextManager[psycopg.Connection[Any]]: ...

    def multi_host(self, user: str, password: str, db: str) -> str: ...


class Pair:
    """Primary + streaming standby on a private network; ports published on 127.0.0.1."""

    def __init__(self, *, synchronous: bool) -> None:
        self.tag = secrets.token_hex(3)
        self.password = secrets.token_hex(16)
        self.network = f"ug-b4-{self.tag}"
        self.synchronous = synchronous
        self.generation = 0
        sh("docker", "network", "create", self.network)
        self.nodes: list[Node] = []
        try:
            self.primary = self._run_primary()
            self.standby = self._run_standby(self.primary)
        except BaseException:
            self.stop()
            raise

    def _name(self) -> str:
        self.generation += 1
        return f"ug-b4-{self.tag}-n{self.generation}"

    def _port(self, name: str) -> int:
        return int(sh("docker", "port", name, "5432/tcp").rsplit(":", 1)[1])

    def _run_primary(self) -> Node:
        name = self._name()
        sh("docker", "run", "-d", "--name", name, "--network", self.network,
           "--network-alias", name, "-e", f"POSTGRES_PASSWORD={self.password}",
           "-p", "127.0.0.1::5432", IMAGE, *PG_ARGS.split())  # fmt: skip
        node = Node(name, self._port(name))
        self.nodes.append(node)
        self._wait(node, recovery=False)
        sh("docker", "exec", name, "sh", "-c",
           'echo "host replication all all scram-sha-256" >> "$PGDATA/pg_hba.conf"')  # fmt: skip
        with self.admin(node) as conn:
            conn.execute("SELECT pg_reload_conf()")
            names = "*" if self.synchronous else ""
            conn.execute(f"ALTER SYSTEM SET synchronous_standby_names = '{names}'")
            conn.execute("SELECT pg_reload_conf()")
        return node

    def _run_standby(self, source: Node) -> Node:
        name = self._name()
        script = (
            'set -e; until gosu postgres pg_basebackup -D "$PGDATA" -R -X stream -c fast '
            f"-d 'host={source.name} user=postgres application_name={name}'; "
            'do rm -rf "$PGDATA"/* ; sleep 0.5; done; '
            f"exec docker-entrypoint.sh postgres {PG_ARGS}"
        )
        sh("docker", "run", "-d", "--name", name, "--network", self.network,
           "--network-alias", name, "-e", f"PGPASSWORD={self.password}",
           "-e", f"POSTGRES_PASSWORD={self.password}", "-p", "127.0.0.1::5432",
           "--entrypoint", "sh", IMAGE, "-c", script)  # fmt: skip
        node = Node(name, self._port(name))
        self.nodes.append(node)
        self._wait(node, recovery=True)
        self.wait_streaming(source, name)
        return node

    def dsn(self, node: Node, db: str = "postgres") -> str:
        return f"postgresql://postgres:{self.password}@127.0.0.1:{node.port}/{db}"

    @contextmanager
    def admin(self, node: Node, db: str = "postgres") -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(self.dsn(node, db), autocommit=True, connect_timeout=3) as conn:
            yield conn

    def _wait(self, node: Node, *, recovery: bool) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            try:
                with self.admin(node) as conn:
                    row = conn.execute("SELECT pg_is_in_recovery()").fetchone()
                    if row is not None and row[0] is recovery:
                        return
            except psycopg.OperationalError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"{node.name} not ready")
            time.sleep(0.2)

    def wait_streaming(self, primary: Node, standby: str) -> None:
        wanted = "sync" if self.synchronous else "async"
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            with self.admin(primary) as conn:
                row = conn.execute(
                    "SELECT state, sync_state FROM pg_stat_replication WHERE application_name = %s",
                    (standby,),
                ).fetchone()
            if row == ("streaming", wanted):
                return
            if time.monotonic() > deadline:
                raise RuntimeError(f"{standby} not streaming ({row})")
            time.sleep(0.1)

    def kill_primary(self) -> None:
        sh("docker", "kill", self.primary.name)

    def isolate_standby(self) -> None:
        """Replication stops; both servers stay reachable by clients."""
        with self.admin(self.standby) as conn:
            conn.execute("ALTER SYSTEM SET primary_conninfo = ''")
            conn.execute("SELECT pg_reload_conf()")
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            with self.admin(self.primary) as conn:
                row = conn.execute("SELECT count(*) FROM pg_stat_replication").fetchone()
            if row == (0,):
                return
            if time.monotonic() > deadline:
                raise RuntimeError("standby still streaming")
            time.sleep(0.05)

    def fence_primary(self) -> None:
        """Demote-style fence: new transactions read-only, every client session terminated."""
        with self.admin(self.primary) as conn:
            conn.execute("ALTER SYSTEM SET default_transaction_read_only = on")
            conn.execute("SELECT pg_reload_conf()")
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()"
            )

    def promote(self) -> None:
        sh("docker", "exec", self.standby.name, "psql", "-U", "postgres", "-qAt", "-c",
           "SELECT pg_promote(true, 60)")  # fmt: skip
        self._wait(self.standby, recovery=False)

    def replace_primary(self) -> None:
        """The promoted standby is the primary; the old primary is discarded and rebuilt."""
        sh("docker", "rm", "-f", self.primary.name)
        self.primary, self.standby = self.standby, self._run_standby(self.standby)

    def multi_host(self, user: str, password: str, db: str) -> str:
        """Clients list both servers, the current primary first (as they were configured)."""
        hosts = f"127.0.0.1:{self.primary.port},127.0.0.1:{self.standby.port}"
        return f"postgresql://{user}:{password}@{hosts}/{db}?connect_timeout=2"

    def stop(self) -> None:
        for node in self.nodes:
            sh("docker", "rm", "-f", node.name, check=False)
        sh("docker", "network", "rm", self.network, check=False)


@dataclass
class Ack:
    reservation_id: uuid.UUID
    started: float
    acked: float
    occurred_at: datetime


@dataclass
class Round:
    mode: str
    scenario: str
    acked: int = 0
    lost: int = 0
    lost_after_isolation: int = 0
    unresolved: int = 0
    overshoot_nano: int = 0
    pause_s: float = 0.0
    promotion_s: float = 0.0
    rebuild_s: float = 0.0
    standby_names_after_promotion: str = ""
    flagged: int = 0
    flagged_not_lost: int = 0
    lost_not_flagged: int = 0
    d_charged_nano: int = 0
    errors: dict[str, int] = field(default_factory=dict)


class Load:
    """Paced admission requests; each is re-sent with the same id until acknowledged."""

    def __init__(self, store: AdmissionStore, org: uuid.UUID, rate: float, workers: int) -> None:
        self.store, self.org, self.rate, self.workers = store, org, rate, workers
        self.acks: list[Ack] = []
        self.denied = 0
        self.unresolved = 0
        self.errors: dict[str, int] = {}
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        queue: asyncio.Queue[float] = asyncio.Queue(maxsize=self.workers * 4)
        self._tasks = [asyncio.create_task(self._pace(queue))]
        self._tasks += [asyncio.create_task(self._work(queue)) for _ in range(self.workers)]

    async def stop(self) -> None:
        self._stop.set()
        await asyncio.gather(*self._tasks)

    async def _pace(self, queue: asyncio.Queue[float]) -> None:
        interval = 1 / self.rate
        while not self._stop.is_set():
            await queue.put(time.monotonic())
            await asyncio.sleep(interval)
        for _ in range(self.workers):
            await queue.put(-1.0)

    async def _work(self, queue: asyncio.Queue[float]) -> None:
        while (started := await queue.get()) >= 0:
            await self._one(started)

    async def _one(self, started: float) -> None:
        request = admission(
            BOUND,
            provider="google",
            api="generate_content",
            model="gemini-2.5-flash",
            reservation_id=new_reservation_id(),
        )
        occurred_at = datetime.now(UTC)
        delay = 0.05
        deadline = started + 120
        while True:
            try:
                result = await self.store.admit(self.org, request)
            except (TransientStoreError, OutcomeUnknownError) as error:
                code = error.code
                self.errors[code] = self.errors.get(code, 0) + 1
                if time.monotonic() > deadline:
                    self.unresolved += 1
                    return
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
                continue
            if result.decision is Decision.ADMITTED:
                self.acks.append(Ack(request.reservation_id, started, time.monotonic(),
                                     occurred_at))  # fmt: skip
            else:
                self.denied += 1
            return

    def pause_around(self, at: float) -> float:
        """Longest gap between consecutive acknowledgements from the last one before ``at``."""
        before = [a.acked for a in self.acks if a.acked <= at]
        times = [max(before, default=at), *sorted(a.acked for a in self.acks if a.acked > at)]
        if len(times) == 1:
            return float("inf")
        return max(b - a for a, b in itertools.pairwise(times))


async def settle_and_classify(
    pair: Servers, database: Database, org: uuid.UUID, acks: list[Ack]
) -> tuple[set[uuid.UUID], int]:
    """Ingest every acknowledged call's facts, post them, and read failover_loss."""
    conninfo = pair.multi_host("usagegate_app", database.passwords.app, database.name)
    pool = create_pool(PoolSettings(conninfo=conninfo, min_size=1, max_size=16))
    await pool.open(wait=True)
    try:
        pepper = secrets.token_bytes(32)
        key = await issue_key(pool, pepper, org, frozenset({Scope.INGEST}))
        app = create_app(AdmissionStore(pool), Authenticator(pool, pepper))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api",
            headers={"Authorization": f"Bearer {key.token}"},
            timeout=60,
        ) as http:
            semaphore = asyncio.Semaphore(4)  # the API's limit per organization

            async def ship(ack: Ack) -> None:
                facts = settlement_facts(ack.reservation_id, at=ack.occurred_at,
                                         instance=f"b4-{ack.reservation_id.hex}")  # fmt: skip
                async with semaphore:
                    for _ in range(20):
                        response = await http.post(
                            "/v1/ingest", json=[f.to_json_dict() for f in facts]
                        )
                        if response.status_code == 200:
                            return
                        await asyncio.sleep(0.5)
                    raise RuntimeError(f"ingest failed: {response.status_code} {response.text}")

            await asyncio.gather(*(ship(a) for a in acks))
        while await worker(pool, 500, once=True):
            pass
        async with pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(org),))
            rows = await (
                await conn.execute("SELECT * FROM ug_failover_loss(%s)", (org,))
            ).fetchall()
        flagged = {r["reservation_id"] for r in rows}
        return flagged, sum(r["charged_nano"] + r["uncertain_nano"] for r in rows)
    finally:
        await pool.close()


def new_org(pair: Servers, database: Database, admissions: int) -> uuid.UUID:
    org, node = uuid.uuid4(), uuid.uuid4()
    with pair.admin(pair.primary, database.name) as conn:
        conn.execute("INSERT INTO usagegate.orgs (org_id, name) VALUES (%s, %s)",
                     (org, f"b4-{org.hex[:8]}"))  # fmt: skip
    app = f"postgresql://usagegate_app:{database.passwords.app}@127.0.0.1:{pair.primary.port}"
    with psycopg.connect(f"{app}/{database.name}", autocommit=True) as conn:
        conn.execute(
            "SELECT ug_create_node(%s, %s, NULL, 'root', '{}'::jsonb, %s, 'lifetime', 'UTC', "
            "NULL, NULL, false)",
            (org, node, BOUND * admissions),
        )
    return org


def present(pair: Servers, database: Database, org: uuid.UUID) -> set[uuid.UUID]:
    with pair.admin(pair.primary, database.name) as conn:
        rows = conn.execute(
            "SELECT reservation_id FROM usagegate.reservations WHERE org_id = %s",
            (org,),
        ).fetchall()
    return {r[0] for r in rows}


async def one_round(
    pair: Pair, database: Database, scenario: str, args: argparse.Namespace
) -> Round:
    mode = "sync" if pair.synchronous else "async"
    # The budget runs out shortly after the failover, so a lost (async) admission, whose
    # capacity the new primary no longer holds, shows up as overshoot of the node limit.
    budget = int(args.rate * (args.before + 1.0))
    org = new_org(pair, database, budget)
    conninfo = pair.multi_host("usagegate_app", database.passwords.app, database.name)
    topology = Topology()
    pool = create_pool(
        PoolSettings(conninfo=conninfo, min_size=4, max_size=args.workers, acquire_timeout_s=2),
        configure=topology.configure,
    )
    await pool.open(wait=True)
    store = AdmissionStore(pool, topology=topology, commit_timeout_s=args.commit_timeout)
    load = Load(store, org, args.rate, args.workers)
    load.start()
    try:
        await asyncio.sleep(args.before)
        event = time.monotonic()
        if scenario == "kill":
            await asyncio.to_thread(pair.kill_primary)
            await asyncio.to_thread(pair.promote)
        elif scenario == "stale-unfenced":
            await asyncio.to_thread(pair.isolate_standby)
            await asyncio.to_thread(pair.promote)
            await asyncio.sleep(args.isolated)  # clients may still reach the old primary
            await asyncio.to_thread(pair.kill_primary)  # fenced only now
        else:  # stale-fenced
            await asyncio.to_thread(pair.isolate_standby)
            await asyncio.to_thread(pair.fence_primary)
            await asyncio.to_thread(pair.promote)
        promoted = time.monotonic()
        with pair.admin(pair.standby) as conn:
            row = conn.execute("SHOW synchronous_standby_names").fetchone()
        standby_names = row[0] if row else "?"
        await asyncio.to_thread(pair.replace_primary)
        rebuilt = time.monotonic()
        deadline = time.monotonic() + 120
        while not [a for a in load.acks if a.acked > promoted] and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        await asyncio.sleep(args.after)
    finally:
        await load.stop()
        await pool.close()
    acked = {a.reservation_id for a in load.acks}
    survivors = present(pair, database, org)
    lost = acked - survivors
    flagged, charged = await settle_and_classify(pair, database, org, load.acks)
    isolated_window = {a.reservation_id for a in load.acks if a.started >= event}
    return Round(
        mode=mode,
        scenario=scenario,
        acked=len(acked),
        lost=len(lost),
        lost_after_isolation=len(lost & isolated_window),  # requests started after the event
        unresolved=load.unresolved,
        overshoot_nano=max(0, len(acked) * BOUND - BOUND * budget),
        pause_s=load.pause_around(event),
        promotion_s=promoted - event,
        rebuild_s=rebuilt - promoted,
        standby_names_after_promotion=standby_names,
        flagged=len(flagged),
        flagged_not_lost=len(flagged - lost),
        lost_not_flagged=len(lost - flagged),
        d_charged_nano=charged,
        errors=dict(load.errors),
    )


def p99(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.99 * (len(ordered) - 1)))]


def summarize(rounds: list[Round]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in sorted({(r.mode, r.scenario) for r in rounds}):
        group = [r for r in rounds if (r.mode, r.scenario) == key]
        pauses = [r.pause_s for r in group]
        out[f"{key[0]}/{key[1]}"] = {
            "rounds": len(group),
            "acknowledged": sum(r.acked for r in group),
            "lost_acknowledged": sum(r.lost for r in group),
            "lost_per_round": [r.lost for r in group],
            "lost_from_isolated_primary": sum(r.lost_after_isolation for r in group),
            "overshoot_nano": sum(r.overshoot_nano for r in group),
            "D_nano_per_round": [r.d_charged_nano for r in group],
            "D_usd_total": sum(r.d_charged_nano for r in group) / 1e9,
            "failover_loss_flagged": sum(r.flagged for r in group),
            "flagged_but_not_lost": sum(r.flagged_not_lost for r in group),
            "lost_but_not_flagged": sum(r.lost_not_flagged for r in group),
            "unresolved_requests": sum(r.unresolved for r in group),
            "pause_s": {
                "p50": statistics.median(pauses),
                "p99": p99(pauses),
                "max": max(pauses),
            },
            "promotion_s_p50": statistics.median(r.promotion_s for r in group),
        }
    return out


async def run(args: argparse.Namespace) -> dict[str, Any]:
    rounds: list[Round] = []
    scenarios = (("kill", args.kills), ("stale-unfenced", args.stale), ("stale-fenced", args.stale))
    for mode in args.modes:
        pair = Pair(synchronous=mode == "sync")
        try:
            database = create_database(Cluster(admin_dsn=pair.dsn(pair.primary)))
            # Wait until the schema has reached the standby before the first round.
            await asyncio.to_thread(pair.wait_streaming, pair.primary, pair.standby.name)
            for scenario, count in scenarios:
                for index in range(count):
                    result = await one_round(pair, database, scenario, args)
                    rounds.append(result)
                    print(
                        f"{mode:5} {scenario:15} #{index + 1:2}: acked={result.acked:4} "
                        f"lost={result.lost:3} isolated_lost={result.lost_after_isolation:3} "
                        f"flagged={result.flagged:3} D=${result.d_charged_nano / 1e9:.6f} "
                        f"pause={result.pause_s:6.2f}s promotion={result.promotion_s:5.2f}s",
                        flush=True,
                    )
        finally:
            pair.stop()
    return {
        "benchmark": "B4",
        "at": datetime.now(UTC).isoformat(),
        "environment": {
            "machine": platform.machine(),
            "system": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "postgres": IMAGE,
            "docker": sh("docker", "version", "--format", "{{.Server.Version}}", check=False),
        },
        "config": {k: v for k, v in vars(args).items() if k != "out"},
        "summary": summarize(rounds),
        "rounds": [asdict(r) for r in rounds],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kills", type=int, default=20)
    parser.add_argument("--stale", type=int, default=5)
    parser.add_argument("--rate", type=float, default=1000.0, help="admissions/s (B1 rate)")
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--before", type=float, default=1.5, help="load seconds before event")
    parser.add_argument("--after", type=float, default=0.5, help="load seconds after recovery")
    parser.add_argument("--isolated", type=float, default=3.0, help="unfenced seconds")
    parser.add_argument("--commit-timeout", type=float, default=2.0)
    parser.add_argument("--modes", nargs="+", choices=("sync", "async"), default=["sync", "async"])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        result = asyncio.run(run(args))
        text = json.dumps(result, indent=2, default=str)
        if args.out:
            args.out.write_text(text + "\n")
        print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
