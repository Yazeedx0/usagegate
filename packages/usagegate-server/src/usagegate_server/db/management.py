from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import UUID

from psycopg import AsyncConnection, Error, OperationalError, sql
from psycopg.types.json import Jsonb

from usagegate_server.admission import Pool
from usagegate_server.auth import IssuedKey, Principal, Scope, WebPrincipal
from usagegate_server.backend.models import User
from usagegate_server.db.fairness import Work
from usagegate_server.management.models import (
    Budget,
    Change,
    Create,
    Credential,
    NodePolicy,
    Rename,
    Window,
)


class ManagementError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


Row = dict[str, Any]
Connection = AsyncConnection[Row]


@asynccontextmanager
async def tenant(pool: Pool, org: UUID) -> AsyncIterator[Connection]:
    async with pool.borrow(Work.CONSOLE, org) as c, c.transaction():
        await c.execute("select set_config('usagegate.org_id',%s,true)", (str(org),))
        yield c


@asynccontextmanager
async def admin(
    pool: Pool,
    who: Principal,
    *,
    allow_subtree: bool = False,
    permission: Scope = Scope.ADMIN,
) -> AsyncIterator[Connection]:
    allowed = Scope.ADMIN in who.scopes or permission in who.scopes
    if (who.subtree and not allow_subtree) or not allowed:
        raise ManagementError(403, "Organization administrator required")
    try:
        async with tenant(pool, who.org_id) as c:
            if isinstance(who, WebPrincipal):
                valid = await (
                    await c.execute(
                        """select 1 from console_sessions s
                  join console_users u using(org_id,login) where s.id=%s and u.enabled
                  and u.role='admin' and u.subtree is null and u.salt=s.user_salt
                  and s.seen>now()-interval '30 minutes' and s.issued>now()-interval '12 hours'
                  for share""",
                        (who.session_hash,),
                    )
                ).fetchone()
                if not valid:
                    raise ManagementError(403, "Session revoked")
                yield c
                return
            if not await (
                await c.execute(
                    """select 1 from api_credentials where key_id=%s
              and revoked_at is null and (expires_at is null or expires_at>clock_timestamp())
              and ('admin'=any(scopes) or %s=any(scopes))
              and node_subtree is not distinct from %s::uuid for share""",
                    (who.key_id, permission.value, who.subtree),
                )
            ).fetchone():
                raise ManagementError(403, "Credential inactive")
            yield c
    except OperationalError as exc:
        # Timeout, lock wait or lost connection: not a conflict with the caller's data.
        raise ManagementError(
            503, "Database busy or unavailable; check the current state, then retry"
        ) from exc
    except Error as exc:
        raise ManagementError(409, "Transaction failed") from exc


async def history(
    c: Connection,
    org: UUID,
    actor: str,
    resource: str,
    target: str,
    *,
    body: Change | User,
    data: Row | None = None,
) -> int:
    if resource == "budget":
        result = await (
            await c.execute(
                """select to_jsonb(n) configuration
            from budget_nodes n where node_id=%s and version=%s""",
                (target, body.version),
            )
        ).fetchone()
        saved = await (
            await c.execute(
                """select to_jsonb(n) configuration from budget_nodes n
            where node_id=%s and version=%s""",
                (target, body.version + 1),
            )
        ).fetchone()
        if saved is None:
            raise ManagementError(409, "Missing configuration")
        data = saved["configuration"]
        prior = result
    else:
        prior = await current(c, resource, target)
    if resource != "budget" and (prior or {"version": 0})["version"] != body.version:
        raise ManagementError(409, "Stale version")
    await c.execute(
        """insert into admin_history
      (org_id,resource,target,version,actor,reason,previous,configuration)
      values(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            org,
            resource,
            target,
            body.version + 1,
            actor,
            body.reason,
            Jsonb(prior["configuration"]) if prior else None,
            Jsonb(data if data is not None else body.model_dump(mode="json")),
        ),
    )
    return body.version + 1


async def change_budget(c: Connection, org: UUID, actor: str, node: UUID, b: Budget) -> int:
    e = b.escrow
    row = await (
        await c.execute(
            "select ug_configure_node(%s,%s,%s,%s,%s,%s,%s,%s) v",
            (
                org,
                node,
                b.limit_nano,
                "on" if e else "off",
                e and e.grant_nano,
                e and e.exact_threshold_nano,
                e and e.idle_seconds,
                b.suspended,
            ),
        )
    ).fetchone()
    if not row or row["v"] != b.version + 1:
        raise ManagementError(409, "Stale budget")
    return await history(c, org, actor, "budget", str(node), body=b)


async def change_failure_policy(c: Connection, who: Principal, node: UUID, b: NodePolicy) -> int:
    current_version = await (
        await c.execute(
            "select 1 from budget_nodes where node_id=%s and valid_to is null and version=%s "
            "for update",
            (node, b.version),
        )
    ).fetchone()
    if not current_version:
        raise ManagementError(409, "Unknown node or stale version")
    lease = b.lease
    try:
        await c.execute(
            "select ug_set_failure_policy(%s,%s,%s,%s,%s,%s,%s)",
            (
                who.org_id,
                node,
                b.policy.value,
                b.acknowledge_unbounded_exposure,
                lease and lease.amount_nano,
                lease and lease.ttl_seconds,
                lease and lease.max_percent,
            ),
        )
    except Error as error:
        if error.sqlstate == "UGARG":  # e.g. fail_open below a fail_closed ancestor
            raise ManagementError(422, error.diag.message_primary or "Invalid policy") from error
        raise
    return await history(c, who.org_id, who.key_id, "budget", str(node), body=b)


TABLES = {
    "admission-metrics": "admission_metrics",
    "credential-activity": "credential_activity",
    "repairs": "repair_log",
    "jobs": "service_jobs",
    "health": "operating_status",
    "findings": "counter_findings",
    "holds": "active_holds",
    "uncertain": "outstanding_charges",
    "budgets": "budget_nodes",
    "counters": "budget_counters",
    "requests": "reservations",
    "leases": "escrow_leases",
    "client-leases": "client_lease_status",
    "usage": "event_inbox",
    "ledger": "journal",
    "entries": "postings",
    "unpriced": "unpriced_suspense",
    "audit": "admin_history",
    "settings": "current_settings",
    "alerts": "alert_outbox",
    "deliveries": "alert_delivery",
    "credentials": "api_credentials",
    "organizations": "orgs",
    "attempts": "attempts",
    "timeline": "reservation_transitions",
    "analytics": "spend_hourly",
    "customers": "customers",
    "plans": "customer_plans",
    "customer-nodes": "customer_nodes",
    "estimates": "client_evidence",
    "redrives": "alert_redrive",
}


async def browse(
    c: Connection,
    resource: str,
    *,
    subtree: UUID | None = None,
    q: str = "",
    limit: int = 100,
    offset: int = 0,
    order: Literal["asc", "desc"] = "desc",
) -> list[Row]:
    if resource not in TABLES:
        raise ManagementError(404, "Unknown collection")
    clause = sql.SQL("")
    args: list[Any] = []
    if subtree:
        args.append(subtree)
        if resource == "requests":
            clause = sql.SQL(
                "where t.kind='call' and "
                "t.chain @> jsonb_build_array(jsonb_build_object('node_id',%s::uuid))"
            )
        elif resource in {"budgets", "counters", "analytics"}:
            clause = sql.SQL("""where t.node_id in (with recursive tree as (
              select %s::uuid node_id union select n.node_id from budget_nodes n
              join tree on tree.node_id=n.parent_id where n.valid_to is null)
              select node_id from tree)""")
        else:
            raise ManagementError(403, "Outside scope")
    elif resource == "requests":
        clause = sql.SQL("where t.kind='call'")
    if resource == "entries":
        statement = sql.SQL("""select item from
          (select to_jsonb(t)-'verifier'-'fingerprint' || jsonb_build_object(
             'account_kind', a.kind, 'account_ref', a.ref) item
           from postings t join ledger_accounts a
             on a.org_id=t.org_id and a.account_id=t.account_id
           where true {}) s
          where strpos(lower(item::text),lower(%s))>0
          order by coalesce(item->>'changed_at',item->>'created_at',item->>'posted_at',
          item->>'bucket',item->>'valid_from') {},item limit %s offset %s""").format(
            clause, sql.SQL(order)
        )
    else:
        statement = sql.SQL("""select item from
          (select to_jsonb(t)-'verifier'-'fingerprint' item from {} t {}) s
          where strpos(lower(item::text),lower(%s))>0
          order by coalesce(item->>'changed_at',item->>'created_at',item->>'posted_at',
          item->>'bucket',item->>'valid_from') {},item limit %s offset %s""").format(
            sql.Identifier(TABLES[resource]), clause, sql.SQL(order)
        )
    return [
        r["item"] for r in await (await c.execute(statement, (*args, q, limit, offset))).fetchall()
    ]


async def insert_node(c: Connection, who: Principal, node: UUID, b: Create) -> None:
    await c.execute(
        "select ug_create_node(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            who.org_id,
            node,
            b.parent,
            b.name,
            Jsonb(b.selector),
            b.limit_nano,
            b.window,
            b.timezone,
            b.seconds,
            b.anchor,
            b.strict,
        ),
    )


async def disable_key(c: Connection, key: str) -> None:
    result = await c.execute(
        """update api_credentials set revoked_at=now()
      where key_id=%s and revoked_at is null""",
        (key,),
    )
    if result.rowcount != 1:
        raise ManagementError(404, "No active key")


async def insert_key(
    c: Connection, who: Principal, key: IssuedKey, digest: bytes, b: Credential
) -> None:
    await c.execute(
        """insert into api_credentials
     (org_id,key_id,verifier,scopes,node_subtree,expires_at) values(%s,%s,%s,%s,%s,%s)""",
        (who.org_id, key.key_id, digest, [s.value for s in b.scopes], b.subtree, b.expires),
    )


async def current(c: Connection, resource: str, target: str) -> Row | None:
    return await (
        await c.execute(
            """select configuration,version from current_settings
      where resource=%s and target=%s""",
            (resource, target),
        )
    ).fetchone()


async def serialize_catalog(c: Connection, org: UUID) -> None:
    await c.execute(
        "select pg_advisory_xact_lock(hashtextextended(%s,0))", ("pricing:" + str(org),)
    )


async def rename(c: Connection, name: str) -> None:
    await c.execute(
        "update orgs set name=%s where org_id=current_setting('usagegate.org_id')::uuid", (name,)
    )


@asynccontextmanager
async def node_admin(
    pool: Pool,
    who: Principal,
    node: UUID | None,
    *,
    permission: Scope = Scope.ADMIN,
) -> AsyncIterator[Connection]:
    async with admin(pool, who, allow_subtree=True, permission=permission) as c:
        if who.subtree:
            matched = await (
                await c.execute(
                    """with recursive path as (
              select node_id,parent_id from budget_nodes where node_id=%s and valid_to is null
              union select n.node_id,n.parent_id from budget_nodes n join path p
              on p.parent_id=n.node_id where n.valid_to is null)
              select 1 from path where node_id=%s""",
                    (node, who.subtree),
                )
            ).fetchone()
            if not matched:
                raise ManagementError(403, "Outside administrator subtree")
        yield c


async def revise(c: Connection, who: Principal, node: UUID, body: Window | Rename) -> int:
    old = await (
        await c.execute(
            """select * from budget_nodes where node_id=%s and
        valid_to is null and version=%s for update""",
            (node, body.version),
        )
    ).fetchone()
    if not old:
        raise ManagementError(409, "Unknown node or stale version")
    if isinstance(body, Window):
        fixed = body.window == "fixed"
        if fixed != (body.seconds is not None) or fixed != (body.anchor is not None):
            raise ManagementError(422, "Only fixed windows require both seconds and anchor")
        await c.execute("select now() at time zone %s", (body.timezone,))
        old.update(
            window_kind=body.window,
            window_tz=body.timezone,
            window_seconds=body.seconds,
            window_anchor=body.anchor,
        )
    else:
        old.update(name=body.name)
    await c.execute(
        """with closed as (update budget_nodes set valid_to=ug_now()
        where node_id=%(node_id)s and valid_to is null returning *)
        insert into budget_nodes(org_id,node_id,version,parent_id,name,selector,limit_nano,
            window_kind,window_tz,window_seconds,window_anchor,strict,valid_from,escrow,
            escrow_grant_nano,escrow_exact_threshold_nano,escrow_idle_seconds,suspended)
        select org_id,node_id,version+1,parent_id,%(name)s,selector,limit_nano,
          %(window_kind)s,%(window_tz)s,%(window_seconds)s,%(window_anchor)s,"strict",
          valid_to,escrow,escrow_grant_nano,escrow_exact_threshold_nano,escrow_idle_seconds,
          suspended from closed""",
        old,
    )
    return await history(c, who.org_id, who.key_id, "budget", str(node), body=body)


async def archive(c: Connection, who: Principal, node: UUID, b: Change) -> int:
    row = await (
        await c.execute(
            """select limit_nano from budget_nodes where node_id=%s
        and valid_to is null and version=%s for update""",
            (node, b.version),
        )
    ).fetchone()
    if not row:
        raise ManagementError(409, "Unknown node or stale version")
    command = Budget(
        version=b.version, reason=b.reason, limit_nano=row["limit_nano"], suspended=True
    )
    version = await change_budget(c, who.org_id, who.key_id, node, command)
    await history(
        c,
        who.org_id,
        who.key_id,
        "archive",
        f"{node}/{version}",
        body=Change(version=0, reason=b.reason),
        data={"node": str(node), "version": version},
    )
    return version


async def node_history(c: Connection, node: UUID) -> Row:
    versions = await (
        await c.execute(
            """select node_id,version,name,parent_id,selector,limit_nano,window_kind,
            window_tz,window_seconds,window_anchor,window_revision,strict,suspended,
            escrow,escrow_grant_nano,escrow_exact_threshold_nano,escrow_idle_seconds,
            failure_policy,fail_open_acknowledged,client_lease_amount_nano,
            client_lease_ttl_seconds,client_lease_max_percent,
            valid_from,valid_to from budget_nodes where node_id=%s
            order by version desc""",
            (node,),
        )
    ).fetchall()
    audits = await (
        await c.execute(
            """select version,actor,reason,changed_at,previous,configuration
            from admin_history where resource='budget' and target=%s
            order by version desc limit 200""",
            (str(node),),
        )
    ).fetchall()
    return {"versions": [dict(row) for row in versions], "configuration_history": audits}
