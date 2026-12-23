import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from uuid import UUID, uuid4

from usagegate_server.admission import Pool
from usagegate_server.db.management import Connection, ManagementError, history, tenant
from usagegate_server.management.models import Change


def password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=67108864)


def session_id(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


@dataclass(frozen=True)
class Session:
    org: UUID
    login: str
    csrf: str

    @property
    def actor(self) -> str:
        return "user:" + self.login


async def sign_in(pool: Pool, org: UUID, login: str, password: str) -> str:
    async with tenant(pool, org) as c:
        await c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (str(org) + login,))
        limit = await (
            await c.execute(
                """select count(*)>=5 blocked from login_attempts
          where login=%s and at_time>now()-interval '1 minute'""",
                (login,),
            )
        ).fetchone()
        if limit and limit["blocked"]:
            raise ManagementError(429, "Try again in one minute")
        if not await (await c.execute("select 1 from orgs")).fetchone():
            raise ManagementError(401, "Invalid login")
        await c.execute("insert into login_attempts(org_id,login) values(%s,%s)", (org, login))
    async with tenant(pool, org) as c:
        user = await (
            await c.execute(
                """select salt,digest from console_users
          where enabled and login=%s""",
                (login,),
            )
        ).fetchone()
    # Slow on purpose, so it runs while no connection is held. The insert below checks that the
    # user was neither disabled nor given another password meanwhile.
    check = await asyncio.to_thread(password_hash, password, user["salt"] if user else bytes(16))
    if not user or not secrets.compare_digest(check, user["digest"]):
        raise ManagementError(401, "Invalid login")
    token = secrets.token_urlsafe(32)
    async with tenant(pool, org) as c:
        created = await c.execute(
            """insert into console_sessions(org_id,login,id,csrf,user_salt)
          select org_id,login,%s,%s,salt from console_users
          where enabled and login=%s and salt=%s""",
            (session_id(token), secrets.token_urlsafe(32), login, user["salt"]),
        )
        if not created.rowcount:
            raise ManagementError(401, "Invalid login")
        await history(
            c, org, "user:" + login, "session", str(uuid4()), body=Change(version=0, reason="Login")
        )
        return token


async def authenticate(c: Connection, org: UUID, token: str, csrf: str | None = None) -> Session:
    row = await (
        await c.execute(
            """update console_sessions s set seen=now()
      from console_users u where u.salt=s.user_salt and u.enabled
      and u.role='admin' and u.subtree is null
      and u.login=s.login and u.org_id=s.org_id
      and s.id=%s and s.seen>now()-interval '30 minutes'
      and s.issued>now()-interval '12 hours' returning s.login,s.csrf""",
            (session_id(token),),
        )
    ).fetchone()
    if not row:
        raise ManagementError(401, "Session expired")
    if csrf is not None and not secrets.compare_digest(csrf.encode(), row["csrf"].encode()):
        raise ManagementError(403, "Invalid form token")
    return Session(org, row["login"], row["csrf"])


async def logout(c: Connection, token: str) -> None:
    await c.execute("delete from console_sessions where id=%s", (session_id(token),))
