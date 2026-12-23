from datetime import date, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from usagegate_server.billing.evidence import WriteOff
from usagegate_server.db.management import (
    Connection,
    ManagementError,
    Row,
    history,
)
from usagegate_server.management.models import Change


async def totals(c: Connection, provider: str, start: datetime, end: datetime) -> Row:
    row = await (
        await c.execute(
            """select coalesce(sum(charged_nano),0)::bigint certain,
      coalesce(sum(provisional_nano),0)::bigint provisional,
      count(*) filter(where state in ('HELD','UNCERTAIN','PARTIAL','PROVISIONAL')) unresolved
      from request_records where provider=%s and created_at>=%s and created_at<%s""",
            (provider, start, end),
        )
    ).fetchone()
    if row is None:
        raise ManagementError(409, "Missing totals")
    dropped = await (
        await c.execute(
            """select from request_tombstones t where created_at>=%s and created_at<%s
            and charged_nano<>0 and not exists(select from request_archive a
              where a.org_id=t.org_id and a.reservation_id=t.reservation_id
              and a.created_at=t.created_at) limit 1""",
            (start, end),
        )
    ).fetchone()
    if dropped is not None:  # the provider of these charges is no longer known
        raise ManagementError(409, "Archived request detail of this period was dropped")
    return row


async def adjust(
    c: Connection, target: str, start: datetime, amount: int, prior: Row
) -> str | None:
    if prior.get("journal"):
        await c.execute(
            "select ug_adjust(%s,%s,%s,%s,%s)",
            (target, str(uuid4()), start, -prior["adjustment"], prior["journal"]),
        )
    if not amount:
        return None
    row = await (
        await c.execute(
            "select ug_adjust(%s,%s,%s,%s,null) id", (target, str(uuid4()), start, amount)
        )
    ).fetchone()
    if not row or not row["id"]:
        raise ManagementError(409, "Adjustment failed")
    return str(row["id"])


async def lock_scope(c: Connection, org: UUID, target: str) -> None:
    await c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (str(org) + target,))


async def lock_reservations(c: Connection, provider: str, start: datetime, end: datetime) -> None:
    await c.execute(
        """select reservation_id from reservations where provider=%s
      and created_at>=%s and created_at<%s order by reservation_id for update""",
        (provider, start, end),
    )


async def resolve_zero(
    c: Connection, provider: str, start: datetime, end: datetime, reason: str
) -> None:
    rows = await (
        await c.execute(
            """select reservation_id,state,
      exists(select 1 from unpriced_suspense u where u.reservation_id=r.reservation_id)
      or exists(select 1 from event_inbox e where e.reservation_id=r.reservation_id
      and (posted_at is null or quarantined_reason is not null)) blocked
      from reservations r where provider=%s and created_at>=%s and created_at<%s""",
            (provider, start, end),
        )
    ).fetchall()
    if any(row["blocked"] or row["state"] == "HELD" for row in rows):
        raise ManagementError(409, "Coverage pending")
    for row in rows:
        if row["state"] in ("UNCERTAIN", "PARTIAL", "PROVISIONAL"):
            await c.execute(
                "select ug_evidence_resolution(%s,'aggregate_zero_case',%s)",
                (row["reservation_id"], reason),
            )


async def write_off(c: Connection, rid: UUID, command: WriteOff) -> None:
    row = await (
        await c.execute(
            """select reservation_id from reservations
      where reservation_id=%s and uncertain_nano=%s and provisional_nano=%s
      and state in ('UNCERTAIN','PARTIAL','PROVISIONAL') for update""",
            (rid, command.expected_uncertain, command.expected_provisional),
        )
    ).fetchone()
    if not row:
        raise ManagementError(409, "Exposure changed")
    await c.execute(
        "select ug_evidence_resolution(%s,'operator_writeoff',%s)", (rid, command.reason)
    )


async def discrepancy_alert(
    c: Connection, org: UUID, target: str, version: int, delta: int
) -> None:
    await c.execute(
        """insert into alert_outbox(org_id,alert_id,dedup_key,kind,payload,created_at)
      values(%s,gen_random_uuid(),%s,'discrepancy',jsonb_build_object('delta',%s::bigint),now())
      on conflict do nothing""",
        (org, f"invoice:{target}:{version}", delta),
    )


async def recovery_source(c: Connection, org: UUID, rid: UUID, eid: UUID) -> Row:
    row = await (
        await c.execute(
            """select r.provider,r.created_at,e.payload from reservations r
        join event_inbox e using(org_id,reservation_id)
        join attempts a using(org_id,reservation_id)
        where r.reservation_id=%s and e.event_id=%s and a.outcome_event_id=e.event_id
        and a.unpriced_code is not null and e.payload->>'outcome'='exact'
        and r.provider=a.provider""",
            (rid, eid),
        )
    ).fetchone()
    if not row:
        raise ManagementError(409, "No matching exact usage in suspense")
    await lock_scope(c, org, "recovery/" + row["provider"])
    return row


async def recover_price(c: Connection, rid: UUID, eid: UUID, record: Row) -> None:
    await c.execute("select ug_recover_price(%s,%s,%s)", (rid, eid, Jsonb(record)))


async def coordinate_recovery(
    c: Connection, org: UUID, actor: str, provider: str, created_at: datetime
) -> None:
    """Recompute the latest affected E3 run after a late E1 recovery, reversing its adjustment."""
    row = await (
        await c.execute(
            """select target,version,configuration from current_settings
            where resource='reconciliation'
              and configuration->'mapping'->>'provider'=%s
              and (configuration->'evidence'->>'day')::date =
                (%s::timestamptz at time zone
                 coalesce(configuration->'mapping'->>'timezone','UTC'))::date
            order by version desc limit 1""",
            (provider, created_at),
        )
    ).fetchone()
    if not row:
        return
    last = row["configuration"]
    mapping = last["mapping"]
    timezone = mapping.get("timezone", "UTC")
    day = date.fromisoformat(last["evidence"]["day"])
    start = datetime.combine(day, time(), ZoneInfo(timezone))
    end = start + timedelta(days=1)
    target = row["target"]
    await lock_scope(c, org, target)
    observed = await totals(c, provider, start, end)
    evidence = last["evidence"]
    lines = evidence["lines"]
    provider_total = sum(int(line["nano"]) for line in lines)
    delta = provider_total - int(observed["certain"])
    epsilon = int(evidence.get("epsilon_nano", 0))
    outcome = "matched"
    if abs(delta) > epsilon:
        outcome = "provider_higher" if delta > 0 else "provider_lower"
    zero = (
        bool(evidence.get("gross_without_discounts"))
        and 0 <= delta <= epsilon
        and all(int(line["nano"]) >= 0 and not line.get("credit") for line in lines)
    )
    adjustment = delta - int(observed["provisional"])
    facts = {
        **last,
        **observed,
        "delta": delta,
        "outcome": outcome,
        "zero_candidate": zero,
        "adjustment": adjustment,
    }
    if all(last.get(k) == v for k, v in facts.items() if k != "journal"):
        return
    facts["journal"] = await adjust(c, target, start, adjustment, last)
    version = row["version"]
    await history(
        c,
        org,
        actor,
        "reconciliation",
        target,
        body=Change(version=version, reason="Coordinated correction after unpriced recovery"),
        data=facts,
    )
    if outcome != "matched":
        await discrepancy_alert(c, org, target, version + 1, delta)
