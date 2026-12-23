import argparse
import asyncio
import getpass
import os
import secrets
from uuid import UUID

import psycopg

from usagegate_server.admission import Pool
from usagegate_server.db.sessions import password_hash

# One-time operator bootstrap for a new or existing tenant. No password in argv.


def provision(
    dsn: str, org: UUID, login: str, password: str, *, create_name: str | None = None
) -> None:
    minimum, max_login, max_password = 14, 128, 512
    if not login.strip() or len(login) > max_login or not minimum <= len(password) <= max_password:
        raise ValueError("Login and a password of at least 14 characters required")
    salt = secrets.token_bytes(16)
    digest = password_hash(password, salt)
    with psycopg.connect(dsn) as c:
        c.execute("select set_config('usagegate.org_id',%s,true)", (str(org),))
        c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (str(org),))
        if create_name is not None:
            if not create_name.strip():
                raise ValueError("Organization name required")
            c.execute("insert into orgs(org_id,name) values(%s,%s)", (org, create_name))
        if c.execute("select 1 from console_users where org_id=%s limit 1", (org,)).fetchone():
            raise ValueError("Tenant already initialized")
        c.execute(
            """insert into console_users(org_id,login,salt,digest) values(%s,%s,%s,%s)""",
            (org, login, salt, digest),
        )
        c.execute(
            """insert into admin_history(org_id,actor,resource,target,version,reason,configuration)
          values(%s,session_user,'user',%s,1,'Initial administrator','{"role":"admin"}')""",
            (org, login),
        )


async def setup_initial_admin(
    pool: Pool,
    org: UUID,
    login: str,
    password: str,
    *,
    organization_name: str | None = None,
) -> str:
    """Create the first console administrator via the bootstrap-token endpoint.

    Returns ``created``, ``initialized`` or ``unknown_org``. Password hashing runs off-loop.
    The database function serializes each tenant and checks that no console user exists.
    """
    minimum, max_login, max_password = 14, 128, 512
    clean_login = login.strip()
    if (
        not clean_login
        or len(clean_login) > max_login
        or not minimum <= len(password) <= max_password
    ):
        raise ValueError("Login and a password of at least 14 characters required")
    salt = secrets.token_bytes(16)
    digest = await asyncio.to_thread(password_hash, password, salt)
    async with pool.connection() as conn, conn.transaction():
        row = await (
            await conn.execute(
                "select ug_setup_initial_admin(%s,%s,%s,%s,%s) status",
                (org, clean_login, salt, digest, organization_name),
            )
        ).fetchone()
    if row is None:
        raise RuntimeError("bootstrap function returned no status")
    status: str = row["status"]
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("organization", type=UUID)
    parser.add_argument("login")
    parser.add_argument("--create-name")
    args = parser.parse_args()
    provision(
        os.environ["USAGEGATE_OWNER_DSN"],
        args.organization,
        args.login,
        getpass.getpass(),
        create_name=args.create_name,
    )
