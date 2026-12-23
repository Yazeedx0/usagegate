from uuid import UUID

from psycopg.types.json import Jsonb

from usagegate_server.db.management import Connection, ManagementError, Row


async def enqueue(c: Connection, org: UUID, actor: str, kind: str, args: Row) -> UUID:
    row = await (
        await c.execute(
            """insert into service_jobs(org_id,actor,kind,args)
      values(%s,%s,%s,%s) returning id""",
            (org, actor, kind, Jsonb(args)),
        )
    ).fetchone()
    if not row:
        raise ManagementError(409, "Job unavailable")
    return UUID(str(row["id"]))


async def claim(c: Connection) -> Row | None:
    return await (
        await c.execute("""update service_jobs set status='running',
      available=now()+interval '5 minutes',updated=now(),attempts=attempts+1
      where id=(select id from service_jobs where available<=now()
      and status in ('pending','running') order by available limit 1 for update skip locked)
      returning *""")
    ).fetchone()


async def finish(c: Connection, job: Row, result: Row) -> None:
    await c.execute(
        """update service_jobs set updated=now(),result=%s,
      status=case when %s then 'done' when attempts>=5 then 'failed' else 'pending' end,
      available=now()+make_interval(secs=>power(2,attempts)::int)
      where id=%s and attempts=%s""",
        (Jsonb(result), "error" not in result, job["id"], job["attempts"]),
    )


async def inspect(c: Connection, identifier: UUID) -> Row:
    row = await (
        await c.execute("select * from service_jobs where id=%s", (identifier,))
    ).fetchone()
    if not row:
        raise ManagementError(404, "Unknown job")
    return row


async def acknowledge(c: Connection, identifier: UUID) -> None:
    if not await (
        await c.execute("select 1 from alert_outbox where alert_id=%s", (identifier,))
    ).fetchone():
        raise ManagementError(404, "Unknown alert")


async def schedule(c: Connection, org: UUID, kind: str, account: UUID | None = None) -> Row | None:
    """Serialize decisions for a stream. The last job is its persisted cursor."""
    await c.execute(
        "select pg_advisory_xact_lock(hashtextextended(%s,0))", (f"{org}/{kind}/{account}",)
    )
    return await (
        await c.execute(
            """select *,updated<=now()-interval '1 hour' due
        from service_jobs where kind=%s and actor='scheduler'
        and args->>'account' is not distinct from %s
        order by updated desc limit 1""",
            (kind, str(account) if account else None),
        )
    ).fetchone()


async def channels(c: Connection) -> list[Row]:
    return await (
        await c.execute("""select target,version,configuration->'enabled' enabled
      from current_settings where resource='channel' order by target""")
    ).fetchall()
