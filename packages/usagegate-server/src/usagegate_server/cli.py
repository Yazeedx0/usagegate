import argparse
import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TypeVar

import uvicorn

from usagegate_server import __version__
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import ConfigurationError, app_from_env
from usagegate_server.db import retention
from usagegate_server.db.bootstrap import RolePasswords, bootstrap
from usagegate_server.db.budgets import EscrowSettings, NodeConfiguration, configure_node
from usagegate_server.db.durability import attest, failover_loss, spool_gaps
from usagegate_server.db.migrate import upgrade
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.headless import HeadlessInitError, apply_from_env
from usagegate_server.worker import worker
from usagegate_server.worker_health import SETTLEMENT_STALE_S, Progress, serve

T = TypeVar("T")
ATTESTABLE = ("S2", "S3", "single_node", "managed_zero_loss")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="usagegate-server")
    commands = parser.add_subparsers(dest="command", required=True)

    boot = commands.add_parser("bootstrap", help="create/update database roles and schema")
    boot.add_argument("--admin-dsn", default=os.environ.get("USAGEGATE_ADMIN_DSN"))
    boot.add_argument("--database", default=os.environ.get("USAGEGATE_DATABASE"))

    migrate = commands.add_parser("migrate", help="apply Alembic migrations as the owner")
    migrate.add_argument("--owner-dsn", default=os.environ.get("USAGEGATE_OWNER_DSN"))
    migrate.add_argument("--revision", default="head")

    init = commands.add_parser(
        "init", help="idempotent headless organization/project/admin/key initialization"
    )
    init.add_argument(
        "--config",
        default=os.environ.get("USAGEGATE_HEADLESS_CONFIG"),
        help="optional JSON config file; defaults to USAGEGATE_HEADLESS_* environment variables",
    )

    commands.add_parser("version", help="print the server package version")

    serve = commands.add_parser("serve", help="run the admission HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)

    sweep = commands.add_parser("sweep", help="run one bounded expired-hold sweep per due org")
    sweep.add_argument("--dsn", default=os.environ.get("USAGEGATE_DATABASE_URL"))
    sweep.add_argument("--limit", type=int, default=100)

    reclaim = commands.add_parser(
        "reclaim", help="return the free capacity of idle escrow leases, once per due org"
    )
    reclaim.add_argument("--dsn", default=os.environ.get("USAGEGATE_DATABASE_URL"))
    reclaim.add_argument("--limit", type=int, default=100)

    configure = commands.add_parser(
        "configure-node",
        help="write a new node configuration version (limit, escrow, suspension)",
    )
    configure.add_argument("--dsn", default=os.environ.get("USAGEGATE_DATABASE_URL"))
    configure.add_argument("--org", type=uuid.UUID, required=True)
    configure.add_argument("--node", type=uuid.UUID, required=True)
    configure.add_argument("--limit-nano", type=int, required=True)
    configure.add_argument("--escrow", choices=("off", "on"), default="off")
    configure.add_argument("--escrow-grant-nano", type=int)
    configure.add_argument("--escrow-exact-threshold-nano", type=int)
    configure.add_argument("--escrow-idle-seconds", type=int)
    configure.add_argument("--suspended", action="store_true")

    report = commands.add_parser(
        "durability", help="show the durability mode and S1-S7 status admissions run under"
    )
    report.add_argument("--dsn", default=os.environ.get("USAGEGATE_DATABASE_URL"))

    attest = commands.add_parser(
        "attest",
        help="record (or --revoke) an operator attestation of a durability assumption (owner)",
    )
    attest.add_argument("--owner-dsn", default=os.environ.get("USAGEGATE_OWNER_DSN"))
    attest.add_argument("--assumption", choices=ATTESTABLE, required=True)
    attest.add_argument("--evidence", required=True, help="why it holds (runbook, ticket, SLA)")
    attest.add_argument("--actor", required=True, help="who attests")
    attest.add_argument("--revoke", action="store_true")

    loss = commands.add_parser(
        "failover-report", help="list charges whose admission was lost in a failover (D)"
    )
    loss.add_argument("--dsn", default=os.environ.get("USAGEGATE_DATABASE_URL"))
    loss.add_argument("--org", type=uuid.UUID, required=True)

    _retention_parser(commands)

    for name in ("worker", "audit"):
        job = commands.add_parser(name)
        job.add_argument("--dsn", default=os.environ.get("USAGEGATE_DATABASE_URL"))
        job.add_argument("--limit", type=int, default=250)
        job.add_argument("--once", action="store_true")
        if name == "worker":
            job.add_argument(
                "--health-port", type=int, help="answer /healthz (and /metrics) on this port"
            )
    return parser


def main(argv: Sequence[str] | None = None) -> int:  # noqa: PLR0911, PLR0912, PLR0915 - flat dispatch
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "bootstrap":
        if not args.admin_dsn or not args.database:
            parser.error("bootstrap requires --admin-dsn and --database (or their env equivalents)")
        passwords = RolePasswords(
            owner=_required_env("USAGEGATE_OWNER_PASSWORD"),
            app=_required_env("USAGEGATE_APP_PASSWORD"),
        )
        bootstrap(args.admin_dsn, args.database, passwords)
        return 0
    if args.command == "migrate":
        if not args.owner_dsn:
            parser.error("migrate requires --owner-dsn or USAGEGATE_OWNER_DSN")
        upgrade(args.owner_dsn, args.revision)
        return 0
    if args.command == "init":
        if args.config:
            os.environ["USAGEGATE_HEADLESS_CONFIG"] = args.config
        try:
            summary = apply_from_env(dict(os.environ))
        except HeadlessInitError as error:
            raise SystemExit(f"usagegate-server init: {error}") from error
        print(json.dumps(summary, indent=2, sort_keys=True))  # noqa: T201
        return 0
    if args.command == "version":
        print(__version__)  # noqa: T201
        return 0
    if args.command == "serve":
        try:
            app = app_from_env()
        except ConfigurationError as error:
            raise SystemExit(f"usagegate-server serve: {error}") from error
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    if args.command == "attest":
        if not args.owner_dsn:
            parser.error("attest requires --owner-dsn or USAGEGATE_OWNER_DSN")
        _attest(args)
        return 0
    if args.command == "retention":
        if not args.owner_dsn:
            parser.error("retention requires --owner-dsn or USAGEGATE_OWNER_DSN")
        return _retention(args)
    if not args.dsn:
        parser.error(f"{args.command} requires --dsn or USAGEGATE_DATABASE_URL")
    # The count is reported on stdout; the exit status only says whether the run succeeded
    # (M3 returned the count as the status, which read as failure and wrapped at 256).
    if args.command in ("worker", "audit"):
        auditing = args.command == "audit"
        health_port = None if auditing else args.health_port
        progress = Progress("settlement", SETTLEMENT_STALE_S)

        async def settle(pool: Pool) -> int:
            async with serve(progress, health_port):
                return await worker(
                    pool, args.limit, once=args.once, audit_only=auditing, progress=progress
                )

        count = asyncio.run(_with_pool(args.dsn, settle))
        return int(auditing and count > 0)
    if args.command == "durability":
        report = asyncio.run(
            _with_pool(args.dsn, lambda pool: AdmissionStore(pool).durability_report())
        )
        print(json.dumps(report, indent=2))  # noqa: T201
        return 0
    if args.command == "failover-report":
        return _failover_report(args.dsn, args.org)
    if args.command == "sweep":
        swept = asyncio.run(_with_pool(args.dsn, lambda pool: _sweep(pool, args.limit)))
        print(f"swept {swept} expired holds")  # noqa: T201
        return 0
    if args.command == "reclaim":
        closed = asyncio.run(_with_pool(args.dsn, lambda pool: _reclaim(pool, args.limit)))
        print(f"reclaimed {closed} idle escrow leases")  # noqa: T201
        return 0
    config = _node_configuration(parser, args)
    version = asyncio.run(
        _with_pool(args.dsn, lambda pool: configure_node(pool, args.org, args.node, config))
    )
    print(f"node {args.node} configuration version {version}")  # noqa: T201
    return 0


def _node_configuration(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> NodeConfiguration:
    escrow_values = (
        args.escrow_grant_nano,
        args.escrow_exact_threshold_nano,
        args.escrow_idle_seconds,
    )
    if args.escrow == "on" and None in escrow_values:
        parser.error(
            "--escrow on requires --escrow-grant-nano, --escrow-exact-threshold-nano and "
            "--escrow-idle-seconds (no defaults exist until gate G2 evidence, D4)"
        )
    if args.escrow == "off" and any(v is not None for v in escrow_values):
        parser.error("escrow parameters require --escrow on")
    try:
        return NodeConfiguration(
            limit_nano=args.limit_nano,
            suspended=args.suspended,
            escrow=EscrowSettings(
                grant_nano=args.escrow_grant_nano,
                exact_threshold_nano=args.escrow_exact_threshold_nano,
                idle_seconds=args.escrow_idle_seconds,
            )
            if args.escrow == "on"
            else None,
        )
    except ValueError as error:
        parser.error(str(error))


def _retention_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parent = commands.add_parser(
        "retention",
        help="archive old finished requests; off until enabled for an organization (owner)",
    )
    actions = parent.add_subparsers(dest="action", required=True)
    owner = os.environ.get("USAGEGATE_OWNER_DSN")

    def action(name: str, text: str, *, org: bool = True) -> argparse.ArgumentParser:
        added = actions.add_parser(name, help=text)
        added.add_argument("--owner-dsn", default=owner)
        added.add_argument("--org", type=uuid.UUID, required=org)
        return added

    action("status", "show the policy, a dry run of the next pass and the last runs")
    change = action("set", "change the policy of one organization")
    change.add_argument("--enabled", choices=("yes", "no"), required=True)
    change.add_argument("--inbox-days", type=int, default=retention.DEFAULTS["inbox_days"])
    change.add_argument("--request-days", type=int, default=retention.DEFAULTS["request_days"])
    change.add_argument(
        "--archive-days", type=int, help="drop archived detail after this long (default: never)"
    )
    change.add_argument("--actor", required=True)
    change.add_argument("--reason", required=True)
    run = action("run", "archive for every organization that enabled it, or one", org=False)
    run.add_argument("--batch", type=int, default=retention.BATCH)
    run.add_argument("--every", type=int, help="repeat after this many seconds")
    back = action("restore", "bring archived requests back")
    back.add_argument("--reservation", type=uuid.UUID, action="append", required=True)
    back.add_argument("--reason", required=True)
    export = action("export", "write the archived requests to a gzip file of JSON lines")
    export.add_argument("--output", type=Path, required=True)


def _retention(args: argparse.Namespace) -> int:
    dsn = args.owner_dsn
    if args.action == "set":
        policy = retention.RetentionPolicy(
            enabled=args.enabled == "yes",
            inbox_days=args.inbox_days,
            request_days=args.request_days,
            archive_days=args.archive_days,
        )
        retention.set_policy(dsn, args.org, policy, actor=args.actor, reason=args.reason)
    if args.action in ("set", "status"):
        report: object = retention.status(dsn, args.org)
    elif args.action == "restore":
        count = retention.restore(dsn, args.org, args.reservation, reason=args.reason)
        report = {"restored": count}
    elif args.action == "export":
        report = retention.export(dsn, args.org, args.output)
    else:
        while True:
            report = retention.run(dsn, args.org, batch=args.batch)
            if args.every is None:
                break
            print(json.dumps(report, default=str), flush=True)  # noqa: T201
            time.sleep(args.every)
    print(json.dumps(report, indent=2, default=str))  # noqa: T201
    return 0


def _attest(args: argparse.Namespace) -> None:
    mode, strict = attest(
        args.owner_dsn,
        args.assumption,
        attested=not args.revoke,
        evidence=args.evidence,
        actor=args.actor,
    )
    verb = "revoked" if args.revoke else "attested"
    print(f"{args.assumption} {verb}; mode now {mode}, strict allowed: {strict}")  # noqa: T201


def _failover_report(dsn: str, org: uuid.UUID) -> int:
    rows = failover_loss(dsn, org)
    total = sum(r["charged_nano"] + r["uncertain_nano"] for r in rows)
    for r in rows:
        print(  # noqa: T201
            f"{r['reservation_id']} {r['created_at'].isoformat()} {r['state']} "
            f"{r['provider']}/{r['model']} charged={r['charged_nano']} "
            f"uncertain={r['uncertain_nano']}"
        )
    print(f"{len(rows)} reservations lost in failover, {total} nano-USD (D)")  # noqa: T201
    for gap in spool_gaps(dsn, org):
        lost = gap["before_seq"] - gap["after_seq"] - 1
        print(  # noqa: T201
            f"spool {gap['instance_id']}: {lost} facts lost in a {gap['cause']}, "
            f"detected {gap['detected_at'].isoformat()}; their cost is unknown"
        )
    return 0


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


async def _with_pool(dsn: str, work: Callable[[Pool], Awaitable[T]]) -> T:
    pool = create_pool(PoolSettings(conninfo=dsn, min_size=1, max_size=2))
    await pool.open(wait=True)
    try:
        return await work(pool)
    finally:
        await pool.close()


async def _sweep(pool: Pool, limit: int) -> int:
    store = AdmissionStore(pool)
    total = 0
    for org_id in await store.orgs_with_expired_holds(limit):
        total += await store.sweep(org_id, limit)
    return total


async def _reclaim(pool: Pool, limit: int) -> int:
    store = AdmissionStore(pool)
    total = 0
    for org_id in await store.orgs_with_idle_leases(limit):
        total += await store.reclaim_idle_leases(org_id, limit)
    return total


if __name__ == "__main__":
    raise SystemExit(main())
