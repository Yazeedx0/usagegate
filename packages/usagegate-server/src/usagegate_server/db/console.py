from uuid import UUID

from psycopg.types.json import Jsonb

from usagegate_server.backend.models import SavedView, SavedViewInput, SavedViewPage
from usagegate_server.db.management import Connection, ManagementError

# User-scoped console preferences backed by PostgreSQL.


async def saved_views(c: Connection, login: str, page: SavedViewPage | None) -> list[SavedView]:
    rows = await (
        await c.execute(
            """select view_id,name,page,query,version,created_at,updated_at
            from console_saved_views where login=%s
              and (%s::text is null or page=%s)
            order by updated_at desc,view_id limit 200""",
            (login, page, page),
        )
    ).fetchall()
    return [SavedView(**row) for row in rows]


async def save_view(c: Connection, login: str, identifier: UUID, body: SavedViewInput) -> SavedView:
    name = body.name.strip()
    if not name:
        raise ManagementError(422, "View name is required")
    if body.version == 0:
        await c.execute(
            """insert into console_saved_views(org_id,login,view_id,page,name,query)
            values (current_setting('usagegate.org_id')::uuid,%s,%s,%s,%s,%s)""",
            (login, identifier, body.page, name, Jsonb(body.query)),
        )
    else:
        changed = await c.execute(
            """update console_saved_views set name=%s,query=%s,version=version+1,updated_at=now()
            where login=%s and view_id=%s and page=%s and version=%s""",
            (name, Jsonb(body.query), login, identifier, body.page, body.version),
        )
        if not changed.rowcount:
            raise ManagementError(409, "Saved view changed or does not exist")
    row = await (
        await c.execute(
            """select view_id,name,page,query,version,created_at,updated_at
            from console_saved_views where login=%s and view_id=%s""",
            (login, identifier),
        )
    ).fetchone()
    if row is None:
        raise ManagementError(404, "Unknown saved view")
    return SavedView(**row)


async def delete_view(c: Connection, login: str, identifier: UUID, version: int) -> None:
    changed = await c.execute(
        "delete from console_saved_views where login=%s and view_id=%s and version=%s",
        (login, identifier, version),
    )
    if not changed.rowcount:
        raise ManagementError(409, "Saved view changed or does not exist")
