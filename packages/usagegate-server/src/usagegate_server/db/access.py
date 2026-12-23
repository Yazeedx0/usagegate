import secrets
from uuid import UUID, uuid4

from usagegate_server.backend.models import BrowserSession, Identity, User
from usagegate_server.db.management import Connection, ManagementError, history
from usagegate_server.db.sessions import session_id
from usagegate_server.management.models import Change


async def identify(c: Connection, org: UUID, token: str, csrf: str | None) -> Identity:
    row = await (
        await c.execute(
            """update console_sessions s set seen=now()
      from console_users u where u.salt=s.user_salt and u.enabled
      and u.login=s.login and u.org_id=s.org_id and s.id=%s
      and s.seen>now()-interval '30 minutes' and s.issued>now()-interval '12 hours'
      returning s.login,s.csrf,s.public_id as session,u.role,u.subtree""",
            (session_id(token),),
        )
    ).fetchone()
    if not row:
        raise ManagementError(401, "Session expired")
    if csrf is not None and not secrets.compare_digest(csrf.encode(), row["csrf"].encode()):
        raise ManagementError(403, "Invalid CSRF token")
    return Identity(organization=org, **row)


async def authorize_node(c: Connection, user: Identity, node: UUID | None) -> None:
    if not user.subtree:
        return
    found = await (
        await c.execute(
            """with recursive path as (
      select node_id,parent_id from budget_nodes where valid_to is null and node_id=%s
      union select n.node_id,n.parent_id from budget_nodes n join path p on n.node_id=p.parent_id
      where n.valid_to is null) select 1 from path where node_id=%s""",
            (node, user.subtree),
        )
    ).fetchone()
    if not found:
        raise ManagementError(403, "Outside scope")


async def sessions(c: Connection, user: Identity) -> list[BrowserSession]:
    rows = await (
        await c.execute(
            """select public_id,issued,seen from console_sessions
     where login=%s and issued>now()-interval '12 hours' and seen>now()-interval '30 minutes'
     order by seen desc limit 100""",
            (user.login,),
        )
    ).fetchall()
    return [BrowserSession(**row) for row in rows]


async def revoke(c: Connection, user: Identity, identifier: UUID) -> None:
    await c.execute(
        "delete from console_sessions where login=%s and public_id=%s", (user.login, identifier)
    )
    await history(
        c,
        user.organization,
        user.login,
        "logout",
        str(uuid4()),
        body=Change(version=0, reason="Session revoked"),
        data={"session": str(identifier)},
    )


async def save_user(
    c: Connection, org: UUID, actor: str, b: User, *, salt: bytes | None, digest: bytes | None
) -> int:
    if b.version == 0:
        if not digest:
            raise ManagementError(422, "Password required")
        await c.execute(
            """insert into console_users(org_id,login,salt,digest,role,subtree,enabled)
          values(%s,%s,%s,%s,%s,%s,%s)""",
            (org, b.login, salt, digest, b.role, b.subtree, b.enabled),
        )
    else:
        changed = await c.execute(
            """update console_users set role=%s,subtree=%s,enabled=%s,
           salt=coalesce(%s,salt),digest=coalesce(%s,digest) where login=%s""",
            (b.role, b.subtree, b.enabled, salt, digest, b.login),
        )
        if not changed.rowcount:
            raise ManagementError(404, "Unknown user")
    return await history(
        c, org, actor, "user", b.login, body=b, data=b.model_dump(mode="json", exclude={"password"})
    )


async def reset(c: Connection, user: Identity, old: bytes, salt: bytes, digest: bytes) -> None:
    updated = await c.execute(
        "update console_users set salt=%s,digest=%s where login=%s and digest=%s",
        (salt, digest, user.login, old),
    )
    if not updated.rowcount:
        raise ManagementError(403, "Password mismatch")
    await history(
        c,
        user.organization,
        user.login,
        "password",
        str(uuid4()),
        body=Change(version=0, reason="Password changed"),
    )


async def salt_for(c: Connection, login: str) -> bytes:
    row = await (
        await c.execute("select salt from console_users where login=%s", (login,))
    ).fetchone()
    if not row:
        raise ManagementError(401, "Unknown user")
    return bytes(row["salt"])


async def users(c: Connection) -> list[dict[str, object]]:
    return await (
        await c.execute("""select u.login,u.role,u.subtree,u.enabled,coalesce(s.version,0)
      as version from console_users u left join current_settings s
      on s.resource='user' and s.target=u.login order by u.login limit 500""")
    ).fetchall()


async def check_budget(c: Connection, node: UUID) -> None:
    row = await (
        await c.execute(
            """select 1 from budget_nodes where node_id=%s and valid_to is null
      and selector='{"service":"usagegate-finops"}' and not suspended""",
            (node,),
        )
    ).fetchone()
    if not row:
        raise ValueError("Missing dedicated agent budget")
