from uuid import UUID

from psycopg.types.json import Jsonb

from usagegate_server.backend.models import Identity, Period
from usagegate_server.db.management import Connection, ManagementError, Row


async def turns(c: Connection, user: Identity, conversation: UUID) -> list[Row]:
    return await (
        await c.execute(
            """select turn,created,question,answer,cancelled from discussions
      where login=%s and conversation=%s order by created desc limit 20""",
            (user.login, conversation),
        )
    ).fetchall()


async def start(
    c: Connection, user: Identity, conversation: UUID, question: str, turn: UUID
) -> None:
    await c.execute(
        """insert into discussions(org_id,login,conversation,question,turn)
        values(%s,%s,%s,%s,%s)""",
        (user.organization, user.login, conversation, question, turn),
    )


async def active(c: Connection, user: Identity, turn: UUID) -> bool:
    return bool(
        await (
            await c.execute(
                """select 1 from discussions where login=%s and turn=%s
        and not cancelled and answer is null""",
                (user.login, turn),
            )
        ).fetchone()
    )


async def finish(c: Connection, user: Identity, turn: UUID, answer: Row | None) -> None:
    result = await c.execute(
        """update discussions set cancelled=%s,answer=%s
        where login=%s and turn=%s and not cancelled and answer is null""",
        (answer is None, Jsonb(answer) if answer else None, user.login, turn),
    )
    if not result.rowcount:
        raise ManagementError(409, "Turn unavailable")


async def invoices(c: Connection, period: Period) -> list[Row]:
    return await (
        await c.execute(
            """select target,version,configuration->>'outcome' outcome,
      configuration->>'delta' delta_nano from current_settings where resource='reconciliation'
      and (configuration->'evidence'->>'day')::date >= %s::date
      and (configuration->'evidence'->>'day')::date < %s::date
      order by changed_at desc limit 20""",
            (period.start, period.end),
        )
    ).fetchall()


async def estimates(c: Connection, period: Period) -> list[Row]:
    return await (
        await c.execute(
            """select e.evidence_id,e.reservation_id,e.attempt_no,e.amount_nano::text,
            e.source,e.observed_at,e.reason from client_evidence e
            join reservations r using(org_id,reservation_id)
            where r.created_at>=%s and r.created_at<%s
            order by e.recorded_at desc limit 100""",
            (period.start, period.end),
        )
    ).fetchall()
