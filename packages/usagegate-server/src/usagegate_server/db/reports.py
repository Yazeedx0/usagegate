import base64
import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from psycopg import sql

from usagegate_server.admission import Pool
from usagegate_server.backend.models import Period, Point, Report
from usagegate_server.db.management import Connection, ManagementError, Row
from usagegate_server.db.migrate import SchemaMismatchError, ensure_current

FILTER = """r.created_at>=%(start)s AND r.created_at<%(end)s
 AND (%(node)s::uuid IS NULL OR
 r.chain @> jsonb_build_array(jsonb_build_object('node_id',%(node)s::uuid)))
 AND (%(provider)s::text IS NULL OR r.provider=%(provider)s)
 AND (%(model)s::text IS NULL OR r.model_requested=%(model)s)
 AND (%(value)s::text IS NULL OR r.tags->>%(tag)s::text=%(value)s)"""
GROUPS = {
    "project": "r.tags->>'project'",
    "customer": "r.tags->>'customer'",
    "feature": "r.tags->>'feature'",
    "agent": "r.tags->>'agent'",
    "tag": "r.tags->>%(tag)s::text",
    "endpoint": "r.api",
    "provider": "r.provider",
    "model": "r.model_requested",
    "organization": "r.org_id::text",
    "credential": """(select a.key_id from credential_activity a
  where a.reservation_id=r.reservation_id order by at_time limit 1)""",
    **dict.fromkeys(
        ("day", "hour", "week", "month"), "date_trunc(%(group)s,r.created_at,%(timezone)s)::text"
    ),
}


async def grouped(c: Connection, b: Period) -> Report:
    params = b.model_dump()
    query: sql.Composable
    coverage = "Reservation creation time. Null label means unattributed."
    if b.group in ("retry", "dimension"):
        query = attempt_query(b.group)
        coverage = "Posted attempt amounts" if b.group == "retry" else "Confirmed usage units only"
    elif use_rollup(b):
        query = sql.SQL("""select date_trunc(%(group)s,bucket,%(timezone)s)::text label,
          sum(certain_nano)::text confirmed_nano,sum(provisional_nano)::text provisional_nano
          from spend_hourly where node_id=%(node)s and bucket>=%(start)s and bucket<%(end)s
          and (%(provider)s::text is null or provider=%(provider)s)
          and (%(model)s::text is null or model=%(model)s)
          group by 1 order by 1 limit %(limit)s offset %(offset)s""")
        coverage = "Hourly posting rollups, one node"
    else:
        query = sql.SQL("""select {} label,sum(charged_nano)::text confirmed_nano,
          sum(provisional_nano)::text provisional_nano from request_records r where {}
          group by 1 order by 1 limit %(limit)s offset %(offset)s""").format(
            sql.SQL(GROUPS[b.group]), sql.SQL(FILTER)
        )
    rows = await (await c.execute(query, params)).fetchall()
    if not use_rollup(b):
        requests, charged = await without_detail(c, b)
        if requests:
            coverage += (
                f". Not included: {requests} requests ({charged} nano-USD) in this period, "
                "whose archived detail was dropped"
            )
    return Report(as_of=datetime.now(UTC), points=[Point(**r) for r in rows], coverage=coverage)


def use_rollup(b: Period) -> bool:
    return bool(
        b.node
        and not b.value
        and b.group in ("hour", "day", "week", "month")
        and b.timezone == "UTC"
        and all(
            not any((x.minute, x.second, x.microsecond))
            for x in (b.start.astimezone(UTC), b.end.astimezone(UTC))
        )
    )


def attempt_query(group: str) -> sql.Composed:
    select = sql.SQL("""case when a.attempt_no>1 then 'retry' else 'initial' end label,
      sum(a.posted_nano)::text confirmed_nano""")
    join = sql.SQL("")
    if group == "dimension":
        select = sql.SQL("d.key label,null confirmed_nano,sum(d.value::numeric)::text units")
        join = sql.SQL("cross join lateral jsonb_each_text(a.usage->'confirmed') d")
    return sql.SQL("""select {} from request_records r
       join attempt_records a using(org_id,reservation_id)
       {} where {} group by 1 order by 1 limit %(limit)s offset %(offset)s""").format(
        select, join, sql.SQL(FILTER)
    )


async def totals(c: Connection, b: Period) -> Row:
    # A client lease is counted capacity but not a request: it is in the sums, not the counts.
    query = sql.SQL("""select count(*) filter(where kind='call') requests,
      count(*) filter(where state='DENIED') denied,
      count(*) filter(where state<>'DENIED' and kind='call') accepted,
      count(*) filter(where state='HELD' and kind='call') holds,
      count(*) filter(where exists(select 1 from unpriced_suspense u
        where u.reservation_id=r.reservation_id)) unpriced,
      coalesce(sum(charged_nano),0)::text confirmed_nano,
      coalesce(sum(uncertain_nano),0)::text uncertain_nano,
      coalesce(sum(provisional_nano),0)::text provisional_nano,
      (sum(charged_nano)/nullif(
        count(*) filter(where state<>'DENIED' and kind='call'),0))::text
      cost_per_accepted_nano,
      max(created_at) latest_request from request_records r where {}""").format(sql.SQL(FILTER))
    result = await (await c.execute(query, b.model_dump())).fetchone()
    if result is None:
        raise ManagementError(503, "Query unavailable")
    requests, charged = await without_detail(c, b)
    return {**result, "requests_without_detail": requests, "nano_without_detail": charged}


async def without_detail(c: Connection, b: Period) -> tuple[int, str]:
    """Requests whose archived detail was dropped (ADR-0024).

    Only their budgets and amounts are still known, so no other filter can apply to them and they
    are reported beside the sums instead of inside them.
    """
    row = await (
        await c.execute(
            """select count(*) requests,coalesce(sum(charged_nano),0)::text charged
            from request_tombstones t where created_at>=%(start)s and created_at<%(end)s
            and (%(node)s::uuid is null or %(node)s::uuid=any(nodes))
            and not exists(select from request_archive a where a.org_id=t.org_id
              and a.reservation_id=t.reservation_id and a.created_at=t.created_at)""",
            {"start": b.start, "end": b.end, "node": b.node},
        )
    ).fetchone()
    return (row["requests"], row["charged"]) if row else (0, "0")


async def detail(c: Connection, rid: UUID, subtree: UUID | None) -> Row:
    call = await (
        await c.execute(
            """select to_jsonb(r)-'fingerprint' item from request_records r
       where reservation_id=%s and (%s::uuid is null or chain @>
       jsonb_build_array(jsonb_build_object('node_id',%s::uuid)))""",
            (rid, subtree, subtree),
        )
    ).fetchone()
    if not call:
        raise ManagementError(404, "Unknown request")
    result: Row = {"request": call["item"]}
    archived = await (
        await c.execute(
            "select archived_at from request_archive where reservation_id=%s",
            (rid,),
        )
    ).fetchone()
    for table in ("reservation_transitions", "attempts", "journal", "postings"):
        if table == "postings":
            result[table] = [
                row["item"]
                for row in await (
                    await c.execute(
                        """select to_jsonb(p) || jsonb_build_object(
                          'account_kind', a.kind, 'account_ref', a.ref) item
                        from postings p join ledger_accounts a
                          on a.org_id = p.org_id and a.account_id = p.account_id
                        where p.reservation_id=%s order by p.leg limit 500""",
                        (rid,),
                    )
                ).fetchall()
            ]
            continue
        if archived and table == "reservation_transitions":
            result[table] = await (
                await c.execute(
                    """select t.* from request_archive a cross join lateral
                    jsonb_populate_recordset(null::reservation_transitions,
                      a.detail->'transitions') t where a.reservation_id=%s
                    order by seq limit 500""",
                    (rid,),
                )
            ).fetchall()
            continue
        statement = sql.SQL(
            "select * from {} where reservation_id=%s order by {} limit 500"
        ).format(
            sql.Identifier("attempt_records" if table == "attempts" else table),
            sql.Identifier(
                {
                    "attempts": "attempt_no",
                    "journal": "posted_at",
                    "reservation_transitions": "seq",
                }[table]
            ),
        )
        result[table] = await (await c.execute(statement, (rid,))).fetchall()
    result["archived_at"] = archived["archived_at"] if archived else None
    return result


async def capacity(c: Connection, node: UUID, offset: int = 0) -> list[Row]:
    return await (
        await c.execute(
            """select n.node_id,n.parent_id,n.name,n.version,n.window_kind,
      n.suspended,b.scope_key,b.window_end,n.limit_nano,
      coalesce(b.held_nano,0) held_nano,coalesce(b.spent_nano,0) spent_nano,
      coalesce(b.uncertain_nano,0) uncertain_nano,coalesce(b.escrow_nano,0) escrow_nano,
      n.limit_nano-coalesce(b.held_nano+b.spent_nano+b.uncertain_nano,0) remaining_nano,
      (100*coalesce(b.held_nano+b.spent_nano+b.uncertain_nano,0)::numeric/
       nullif(n.limit_nano,0))::text utilization_percent
      from budget_nodes n left join budget_counters b on n.node_id=b.node_id
      and (window_end is null or window_end>now()) and (window_start is null or window_start<=now())
      where n.valid_to is null and n.node_id=%s order by b.scope_key limit 100 offset %s""",
            (node, offset),
        )
    ).fetchall()


async def ready(pool: Pool) -> None:
    """Readiness: database reachable and schema exactly at this image's migration head."""
    try:
        await ensure_current(pool)
    except SchemaMismatchError as error:
        raise ManagementError(503, str(error)) from error
    async with pool.connection() as c:
        row = await (await c.execute("select 1 AS ok")).fetchone()
        if not row or row["ok"] != 1:
            raise ManagementError(503, "Database unavailable")


async def costs(c: Connection, b: Period) -> list[Row]:
    query = sql.SQL("""select r.provider,r.model_requested model,d->>'dimension' dimension,
       sum((a.pricing->'quantities'->>(d->>'dimension'))::numeric)::text units,
       sum(split_part(d->>'exact','/',1)::numeric/
       split_part(d->>'exact','/',2)::numeric)::text exact_cost_nano
       from request_records r join attempt_records a using(org_id,reservation_id)
       cross join lateral jsonb_array_elements(a.pricing->'lines') d
       where {} and a.outcome='exact' group by 1,2,3 order by 1,2,3
       limit %(limit)s offset %(offset)s""").format(sql.SQL(FILTER))
    return await (await c.execute(query, b.model_dump())).fetchall()


async def priced_attempts(c: Connection, b: Period) -> list[Row]:
    query = sql.SQL("""select a.pricing from attempt_records a join request_records r
        using(org_id,reservation_id) where {} and a.outcome='exact' and a.pricing is not null
        order by r.created_at,r.reservation_id,a.attempt_no limit 2001""").format(sql.SQL(FILTER))
    return await (await c.execute(query, b.model_dump())).fetchall()


REQUEST_SORTS = {
    "created_at",
    "charged_nano",
    "bound_nano",
    "provider",
    "model_requested",
    "state",
}


def _decode_cursor(raw: str, sort: str, order: str) -> tuple[str, str, str] | None:
    if not raw:
        return None
    try:
        padded = raw + "=" * (-len(raw) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded).decode())
        position = str(value["value"]), str(value["created"]), str(value["id"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManagementError(422, "Invalid request cursor") from exc
    if value["sort"] != sort or value["order"] != order:
        raise ManagementError(422, "Cursor belongs to another ordering")
    return position


def _encode_cursor(row: Row, sort: str, order: str) -> str:
    value = {
        "sort": sort,
        "order": order,
        "value": str(row[sort]),
        "created": str(row["created_at"]),
        "id": str(row["reservation_id"]),
    }
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


async def search_requests(
    c: Connection,
    *,
    subtree: UUID | None,
    q: str,
    start: datetime | None,
    end: datetime | None,
    states: list[str],
    provider: str | None,
    model: str | None,
    node: UUID | None,
    project: str | None,
    customer: str | None,
    agent: str | None,
    feature: str | None,
    credential: str | None,
    sort: str = "created_at",
    order: Literal["asc", "desc"],
    limit: int,
    offset: int,
    cursor: str = "",
) -> tuple[list[Row], bool, str | None]:
    """Filtered request explorer query. One parameterized, tenant-scoped keyset query."""
    if start is not None and end is not None and end <= start:
        raise ManagementError(422, "Request time range is empty")
    if sort not in REQUEST_SORTS:
        raise ManagementError(422, "Unknown request sort")
    position = _decode_cursor(cursor, sort, order)
    if position is not None and offset:
        raise ManagementError(422, "Cursor and offset cannot be combined")
    params = {
        "q": q,
        "start": start,
        "end": end,
        "states": states,
        "provider": provider,
        "model": model,
        "node": node,
        "subtree": subtree,
        "project": project,
        "customer": customer,
        "agent": agent,
        "feature": feature,
        "credential": credential,
        "limit": limit + 1,
        "offset": offset,
        "cursor_value": position[0] if position else None,
        "cursor_created": position[1] if position else None,
        "cursor_id": position[2] if position else None,
    }
    comparison = ">" if order == "asc" else "<"
    cursor_clause: sql.Composable = sql.SQL("")
    if position:
        cursor_clause = sql.SQL(
            "and (r.{},r.created_at,r.reservation_id) {} "
            "(%(cursor_value)s,%(cursor_created)s::timestamptz,%(cursor_id)s::uuid)"
        ).format(sql.Identifier(sort), sql.SQL(comparison))
    query = sql.SQL("""select to_jsonb(r)-'fingerprint' item from reservations r
      where r.kind='call'
        and (%(start)s::timestamptz is null or r.created_at>=%(start)s)
        and (%(end)s::timestamptz is null or r.created_at<%(end)s)
        and (%(q)s::text='' or strpos(lower((to_jsonb(r)-'fingerprint')::text),lower(%(q)s))>0)
        and (cardinality(%(states)s::text[])=0 or r.state=any(%(states)s::text[]))
        and (%(provider)s::text is null or r.provider=%(provider)s)
        and (%(model)s::text is null or r.model_requested=%(model)s)
        and (%(project)s::text is null or r.tags->>'project'=%(project)s)
        and (%(customer)s::text is null or r.tags->>'customer'=%(customer)s)
        and (%(agent)s::text is null or r.tags->>'agent'=%(agent)s)
        and (%(feature)s::text is null or r.tags->>'feature'=%(feature)s)
        and (%(node)s::uuid is null or r.chain @> jsonb_build_array(
             jsonb_build_object('node_id',%(node)s::uuid)))
        and (%(subtree)s::uuid is null or r.chain @> jsonb_build_array(
             jsonb_build_object('node_id',%(subtree)s::uuid)))
        and (%(credential)s::text is null or exists (
             select 1 from credential_activity a where a.org_id=r.org_id
               and a.reservation_id=r.reservation_id and a.key_id=%(credential)s))
        {}
      order by r.{} {},r.created_at {},r.reservation_id {}
      limit %(limit)s offset %(offset)s""").format(
        cursor_clause,
        sql.Identifier(sort),
        sql.SQL(order),
        sql.SQL(order),
        sql.SQL(order),
    )
    rows = [row["item"] for row in await (await c.execute(query, params)).fetchall()]
    more = len(rows) > limit
    items = rows[:limit]
    next_cursor = _encode_cursor(items[-1], sort, order) if more and items else None
    return items, more, next_cursor
