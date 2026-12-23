from datetime import UTC, datetime
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from usagegate_server.db.management import Connection, ManagementError, Row, history
from usagegate_server.management.models import (
    MAX_CUSTOMER_ID_LENGTH,
    BulkCustomers,
    Change,
    CustomerChange,
    Estimate,
    Plan,
)

# Customer plans, lazy per-customer budget materialization and E2 evidence records.


async def _record(
    c: Connection,
    org: UUID,
    actor: str,
    *,
    resource: str,
    target: str,
    version: int,
    reason: str,
    previous: Row | None,
    configuration: Row,
) -> None:
    await c.execute(
        """insert into admin_history
        (org_id,resource,target,version,actor,reason,previous,configuration)
        values(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            org,
            resource,
            target,
            version,
            actor,
            reason,
            Jsonb(previous) if previous else None,
            Jsonb(configuration),
        ),
    )


async def put_plan(c: Connection, org: UUID, actor: str, plan_id: UUID, b: Plan) -> int:
    if (
        b.parent is not None
        and not await (
            await c.execute(
                """select 1 from budget_nodes where node_id=%s and valid_to is null""", (b.parent,)
            )
        ).fetchone()
    ):
        raise ManagementError(422, "Unknown plan parent")
    current = await (
        await c.execute(
            """select * from customer_plans where org_id=%s and plan_id=%s
            and valid_to is null for update""",
            (org, plan_id),
        )
    ).fetchone()
    if b.version == 0:
        if current:
            raise ManagementError(409, "Plan already exists")
        version = 1
    else:
        if not current or current["version"] != b.version:
            raise ManagementError(409, "Stale plan")
        await c.execute(
            """update customer_plans set valid_to=ug_now()
            where org_id=%s and plan_id=%s and valid_to is null""",
            (org, plan_id),
        )
        version = b.version + 1
    await c.execute(
        """insert into customer_plans(org_id,plan_id,version,name,timezone,
        day_limit_nano,week_limit_nano,month_limit_nano,strict,parent_id,failure,valid_from)
        values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,ug_now())""",
        (
            org,
            plan_id,
            version,
            b.name,
            b.timezone,
            b.day_limit_nano,
            b.week_limit_nano,
            b.month_limit_nano,
            b.strict,
            b.parent,
            Jsonb(_plan_failure(b, current)),
        ),
    )
    saved = await (
        await c.execute(
            "select to_jsonb(p) cfg from customer_plans p where plan_id=%s and version=%s",
            (plan_id, version),
        )
    ).fetchone()
    prior_row = None
    if current is not None:
        prior_row = await (
            await c.execute(
                "select to_jsonb(p) cfg from customer_plans p where plan_id=%s and version=%s",
                (plan_id, current["version"]),
            )
        ).fetchone()
    await _record(
        c,
        org,
        actor,
        resource="plan",
        target=str(plan_id),
        version=version,
        reason=b.reason,
        previous=prior_row["cfg"] if prior_row else None,
        configuration=saved["cfg"] if saved else b.model_dump(mode="json"),
    )
    return version


def _plan_failure(b: Plan, current: Row | None) -> Row:
    if b.failure is not None:
        lease = b.failure.lease
        return {
            "policy": b.failure.policy.value,
            "acknowledged": b.failure.acknowledge_unbounded_exposure,
            **(lease.model_dump() if lease else {}),
        }
    kept: Row = current["failure"] if current else {"policy": "fail_closed"}
    if b.strict and kept["policy"] == "fail_open":  # a strict budget is never weakened
        return {"policy": "fail_closed"}
    return kept


async def _require_plan(c: Connection, plan_id: UUID) -> None:
    if not await (
        await c.execute(
            """select 1 from customer_plans where plan_id=%s and valid_to is null""", (plan_id,)
        )
    ).fetchone():
        raise ManagementError(422, "Unknown plan")


async def put_customer(
    c: Connection, org: UUID, actor: str, external_id: str, b: CustomerChange
) -> int:
    if not 1 <= len(external_id) <= MAX_CUSTOMER_ID_LENGTH:
        raise ManagementError(422, "Invalid customer identifier")
    current = await (
        await c.execute("select * from customers where external_id=%s for update", (external_id,))
    ).fetchone()
    overrides = b.override_dict()
    if b.version == 0:
        if current:
            raise ManagementError(409, "Customer already exists")
        if b.plan is None:
            raise ManagementError(422, "A plan is required")
        await _require_plan(c, b.plan)
        await c.execute(
            """insert into customers(org_id,external_id,plan_id,version,status,timezone,
            overrides,created_at,updated_at)
            values(%s,%s,%s,1,%s,%s,%s,ug_now(),ug_now())""",
            (
                org,
                external_id,
                b.plan,
                "suspended" if b.suspended else "active",
                b.timezone,
                Jsonb(overrides),
            ),
        )
        version = 1
    else:
        if not current or current["version"] != b.version:
            raise ManagementError(409, "Stale customer")
        plan = b.plan or current["plan_id"]
        await _require_plan(c, plan)
        await c.execute(
            """update customers set plan_id=%s,status=%s,timezone=%s,overrides=%s,
            version=version+1,updated_at=ug_now() where external_id=%s""",
            (
                plan,
                "suspended" if b.suspended else "active",
                b.timezone,
                Jsonb(overrides),
                external_id,
            ),
        )
        version = b.version + 1
    await c.execute(
        "select ug_sync_customer(current_setting('usagegate.org_id')::uuid,%s,ug_now())",
        (external_id,),
    )
    row = await (
        await c.execute("select * from customers where external_id=%s", (external_id,))
    ).fetchone()
    data = _customer_json(row)
    await _record(
        c,
        org,
        actor,
        resource="customer",
        target=external_id,
        version=version,
        reason=b.reason,
        previous=_customer_json(current) if current else None,
        configuration=data,
    )
    return version


def _customer_json(row: Row | None) -> Row:
    if row is None:
        return {}
    return {
        "external_id": row["external_id"],
        "customer_id": str(row["customer_id"]),
        "plan_id": str(row["plan_id"]),
        "version": row["version"],
        "status": row["status"],
        "timezone": row["timezone"],
        "overrides": row["overrides"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


async def bulk_customers(c: Connection, org: UUID, actor: str, b: BulkCustomers) -> Row:
    # Up to 100,000 rows in one all-or-nothing transaction does not fit the role's 5 s limit on
    # slow disks. LOCAL: the limit returns to normal when this transaction ends.
    await c.execute("set local statement_timeout='60s'")
    created = 0
    updated = 0
    common_overrides = b.override_dict()
    if b.external_ids:
        if b.plan is None:
            raise ManagementError(422, "A plan is required")
        await _require_plan(c, b.plan)
        result = await c.execute(
            """insert into customers(org_id,external_id,plan_id,version,status,timezone,
            overrides,created_at,updated_at)
            select %s, external_id, %s, 1, %s, %s, %s, ug_now(), ug_now()
            from unnest(%s::text[]) external_id
            on conflict(org_id,external_id) do nothing""",
            (
                org,
                b.plan,
                "suspended" if b.suspended else "active",
                b.timezone,
                Jsonb(common_overrides),
                b.external_ids,
            ),
        )
        created = max(result.rowcount, 0)
    else:
        for item in b.items:
            current = await (
                await c.execute(
                    "select * from customers where external_id=%s for update",
                    (item.external_id,),
                )
            ).fetchone()
            overrides = item.override_dict()
            if item.version == 0:
                if current:
                    raise ManagementError(409, "Customer already exists")
                if item.plan is None:
                    raise ManagementError(422, "A plan is required")
                await _require_plan(c, item.plan)
                await c.execute(
                    """insert into customers(org_id,external_id,plan_id,version,status,
                    timezone,overrides,created_at,updated_at)
                    values(%s,%s,%s,1,%s,%s,%s,ug_now(),ug_now())""",
                    (
                        org,
                        item.external_id,
                        item.plan,
                        "suspended" if item.suspended else "active",
                        item.timezone,
                        Jsonb(overrides),
                    ),
                )
                created += 1
            else:
                if not current or current["version"] != item.version:
                    raise ManagementError(409, "Stale customer")
                plan = item.plan or current["plan_id"]
                await _require_plan(c, plan)
                await c.execute(
                    """update customers set plan_id=%s,status=%s,timezone=%s,overrides=%s,
                    version=version+1,updated_at=ug_now() where external_id=%s""",
                    (
                        plan,
                        "suspended" if item.suspended else "active",
                        item.timezone,
                        Jsonb(overrides),
                        item.external_id,
                    ),
                )
                updated += 1
    token = str(uuid4())
    await history(
        c,
        org,
        actor,
        "customer-bulk",
        token,
        body=Change(version=0, reason=b.reason),
        data={
            "created": created,
            "updated": updated,
            "plan": str(b.plan) if b.plan else None,
            "external_ids": len(b.external_ids),
            "items": len(b.items),
        },
    )
    return {"created": created, "updated": updated, "total": created + updated}


async def detail(c: Connection, external_id: str) -> Row:
    customer = await (
        await c.execute("select * from customers where external_id=%s", (external_id,))
    ).fetchone()
    if not customer:
        raise ManagementError(404, "Unknown customer")
    plan = await (
        await c.execute(
            """select * from customer_plans where plan_id=%s and valid_to is null""",
            (customer["plan_id"],),
        )
    ).fetchone()
    nodes = await (
        await c.execute(
            """select cn.window_kind,n.node_id,n.version,n.name,n.limit_nano,n.window_kind
            node_window,n.window_tz,n.strict,n.suspended,n.valid_from,
            coalesce(jsonb_agg(to_jsonb(bc) order by bc.window_id) filter
              (where bc.node_id is not null),'[]') counters
            from customer_nodes cn join budget_nodes n on n.org_id=cn.org_id
              and n.node_id=cn.node_id and n.valid_to is null
            left join budget_counters bc on bc.org_id=n.org_id and bc.node_id=n.node_id
            where cn.customer_id=%s
            group by cn.window_kind,n.node_id,n.version,n.name,n.limit_nano,n.window_kind,
              n.window_tz,n.strict,n.suspended,n.valid_from
            order by cn.window_kind""",
            (customer["customer_id"],),
        )
    ).fetchall()
    history_rows = await (
        await c.execute(
            """select version,actor,reason,changed_at,previous,configuration
            from admin_history where resource='customer' and target=%s
            order by version desc limit 50""",
            (external_id,),
        )
    ).fetchall()
    return {
        "customer": _customer_json(customer),
        "plan": {k: v for k, v in plan.items() if k not in {"org_id", "valid_to"}}
        if plan
        else None,
        "nodes": [
            {
                **{k: v for k, v in row.items() if k != "counters"},
                "node_id": str(row["node_id"]),
                "counters": row["counters"],
            }
            for row in nodes
        ],
        "history": history_rows,
    }


async def usage(
    c: Connection,
    external_id: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Row:
    if not await (
        await c.execute("select 1 from customers where external_id=%s", (external_id,))
    ).fetchone():
        raise ManagementError(404, "Unknown customer")
    start = start or datetime(1970, 1, 1, tzinfo=UTC)
    end = end or datetime(9999, 12, 31, tzinfo=UTC)
    rows = await (
        await c.execute(
            """select to_char(date_trunc('day',created_at at time zone 'UTC'),
            'YYYY-MM-DD') bucket_day,
            provider,model_requested model,count(*) filter(where kind='call') requests,
            coalesce(sum(charged_nano),0)::text confirmed_nano,
            coalesce(sum(provisional_nano),0)::text provisional_nano,
            coalesce(sum(uncertain_nano),0)::text uncertain_nano,
            coalesce(sum(hold_nano) filter(where state='HELD'),0)::text held_nano
            from request_records where tags->>'customer'=%s
              and created_at>=%s and created_at<%s
            group by 1,2,3 order by 1 desc,2,3 limit 500""",
            (external_id, start, end),
        )
    ).fetchall()
    return {"customer": external_id, "points": [dict(row) for row in rows]}


async def record_estimate(c: Connection, org: UUID, actor: str, rid: UUID, b: Estimate) -> str:
    # An estimate is new evidence: it brings an archived request back (ADR-0024).
    await c.execute("select ug_restore_requests(%s,%s,'a client estimate arrived')", (org, [rid]))
    reservation = await (
        await c.execute(
            """select reservation_id from reservations where reservation_id=%s""", (rid,)
        )
    ).fetchone()
    if not reservation:
        raise ManagementError(404, "Unknown reservation")
    evidence_id = b.evidence_id or uuid4()
    observed = b.observed_at or datetime.now(UTC)
    inserted = await (
        await c.execute(
            """insert into client_evidence(org_id,evidence_id,reservation_id,attempt_no,
            evidence_class,kind,amount_nano,usage,source,observed_at,actor,reason)
            values(%s,%s,%s,%s,'E2','client_estimate',%s,%s,%s,%s,%s,%s)
            on conflict(org_id,evidence_id) do nothing returning evidence_id""",
            (
                org,
                evidence_id,
                rid,
                b.attempt_no,
                b.amount_nano,
                Jsonb(b.usage),
                b.source,
                observed,
                actor,
                b.reason,
            ),
        )
    ).fetchone()
    if not inserted:
        existing = await (
            await c.execute(
                """select reservation_id,amount_nano,source from client_evidence
                where evidence_id=%s""",
                (evidence_id,),
            )
        ).fetchone()
        if (
            not existing
            or existing["reservation_id"] != rid
            or existing["amount_nano"] != b.amount_nano
            or existing["source"] != b.source
        ):
            raise ManagementError(409, "Conflicting client evidence identifier")
        return str(evidence_id)
    await history(
        c,
        org,
        actor,
        "estimate",
        str(evidence_id),
        body=Change(version=0, reason=b.reason),
        data={
            "reservation_id": str(rid),
            "evidence_class": "E2",
            "kind": "client_estimate",
            "amount_nano": b.amount_nano,
            "source": b.source,
        },
    )
    return str(evidence_id)


async def lock_customer(c: Connection, external_id: str) -> Row | None:
    return await (
        await c.execute("select * from customers where external_id=%s for update", (external_id,))
    ).fetchone()


async def plan_exists(c: Connection, plan_id: UUID) -> bool:
    return bool(
        await (
            await c.execute(
                "select 1 from customer_plans where plan_id=%s and valid_to is null",
                (plan_id,),
            )
        ).fetchone()
    )
