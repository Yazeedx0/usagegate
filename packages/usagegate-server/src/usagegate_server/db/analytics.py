from uuid import UUID

from usagegate_server.db.management import Connection, ManagementError, Row, browse


async def nodes(c: Connection) -> list[Row]:
    return await (
        await c.execute("""select n.*,o.name organization from budget_nodes n
       join orgs o using(org_id) where valid_to is null order by parent_id nulls first,n.name""")
    ).fetchall()


async def summary(c: Connection, node: UUID, days: int) -> Row:
    # Each ancestor has a rollup of its own. Never add different nodes together.
    rows = await (
        await c.execute(
            """select (bucket at time zone 'UTC')::date AS day,
      case when %s=1 then extract(hour from bucket at time zone 'UTC')::int else 0 end hr,
      provider,model,scope_key,sum(certain_nano)::bigint amount,
      sum(provisional_nano)::bigint provisional from spend_hourly
      where node_id=%s and bucket>=date_trunc('day',now(),'UTC')-(%s-1)*interval '1 day'
      group by 1,2,3,4,5 order by 1,2,3,4,5 limit 5001""",
            (days, node, days * 2),
        )
    ).fetchall()
    max_rows = 5000
    if len(rows) > max_rows:
        raise ManagementError(422, "Narrow the reporting period")
    counters = await (
        await c.execute(
            """select scope_key,held_nano,uncertain_nano,spent_nano,
       limit_nano-held_nano-uncertain_nano-spent_nano remaining from budget_counters
       where node_id=%s and (window_end is null or window_end>now())
       and (window_start is null or window_start<=now())""",
            (node,),
        )
    ).fetchall()
    return {"rows": rows, "counters": counters}


async def records(c: Connection, page: str, q: str) -> list[Row]:
    if page in {"reconciliation", "providers"}:
        return await browse(
            c, "settings", q="reconciliation" if page == "reconciliation" else "candidate"
        )
    return await browse(c, page, q=q)


async def drivers(c: Connection, node: UUID, days: int) -> list[Row]:
    """Limit results to the largest changes. Attribute retries using posted attempts."""
    return await (
        await c.execute(
            """
    with periods as (
      select date_trunc('day',now(),'UTC')-(%s-1)*interval '1 day' as boundary
    ), calls as (
      select r.tags->>'project' project,r.tags->>'customer' customer,
        r.model_requested model,r.created_at>=boundary recent,r.charged_nano,
        coalesce((select sum(a.posted_nano) from attempt_records a where a.org_id=r.org_id
        and a.reservation_id=r.reservation_id and a.attempt_no>1),0) retries
      from request_records r cross join periods
      where r.kind='call' and r.created_at>=boundary-%s*interval '1 day'
      and r.chain @> jsonb_build_array(jsonb_build_object('node_id',%s::uuid))
    )
    select project,customer,model,
      sum(case when recent then charged_nano else 0 end)::bigint amount,
      sum(case when recent then 0 else charged_nano end)::bigint previous,
      sum(case when recent then retries else 0 end)::bigint retries,
      count(*) filter(where recent) requests
    from calls group by 1,2,3 order by
      sum(case when recent then charged_nano else -charged_nano end) desc limit 10
    """,
            (days, days, node),
        )
    ).fetchall()
