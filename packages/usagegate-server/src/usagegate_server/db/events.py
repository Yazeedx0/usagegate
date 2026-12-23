from usagegate_server.db.management import Connection, Row


async def revision(c: Connection) -> Row:
    row = await (
        await c.execute("""select
       (select max(changed_at) from admin_history where resource in ('budget','Policy')) budgets,
       (select max(created_at) from alert_outbox) alerts,
       (select max(posted_at) from journal) spending,
       (select max(changed_at) from admin_history where resource='reconciliation') reconciliation,
       (select max(updated) from service_jobs) jobs,
       (select count(*) from event_inbox where posted_at is null) backlog,
       (select mode from ug_durability()) durability""")
    ).fetchone()
    return row or {}
