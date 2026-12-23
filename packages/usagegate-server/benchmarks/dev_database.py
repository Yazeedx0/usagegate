import asyncio
import json
import secrets
from pathlib import Path
from urllib.parse import quote

import psycopg
from console_demo import seed
from pg_harness import Database, install_test_clock

from usagegate_server.admission import AdmissionStore
from usagegate_server.db.bootstrap import RolePasswords, bootstrap
from usagegate_server.db.migrate import upgrade
from usagegate_server.db.pool import PoolSettings, create_pool

# Compose-only bootstrap. The target database and hostname are deliberately fixed.


async def main() -> None:
    runtime = Path("/run/usagegate/runtime")
    secret = quote(Path("/secret/db").read_text().strip(), safe="")
    admin = f"postgresql://postgres:{secret}@db/usagegate_demo"
    keys = Path("/secret/roles")
    if not keys.exists():
        keys.write_text("\n".join(secrets.token_hex(32) for _ in range(3)))
    owner, app, pepper = keys.read_text().splitlines()
    roles = RolePasswords(owner, app)
    bootstrap(admin, "usagegate_demo", roles)
    dsn = f"postgresql://usagegate_app:{app}@db/usagegate_demo"
    db = Database(
        "usagegate_demo",
        admin,
        f"postgresql://usagegate_owner:{owner}@db/usagegate_demo",
        dsn,
        roles,
    )
    upgrade(db.owner_dsn)
    if not runtime.exists():
        install_test_clock(db)
        pool = create_pool(PoolSettings(conninfo=dsn))
        await pool.open(wait=True)
        try:
            password = secrets.token_urlsafe(18)
            for name in ("Northstar", "Juniper"):
                await seed(db, AdmissionStore(pool), password, name, days_back=90)
            Path("/secret/demo").write_text(password)
            with psycopg.connect(db.owner_dsn) as c:
                orgs = c.execute(
                    "select org_id::text, name from usagegate.orgs order by name"
                ).fetchall()
            Path("/run/usagegate/demo.json").write_text(
                json.dumps(
                    {
                        "login": "demo",
                        "password": password,
                        "organizations": [{"id": org_id, "name": name} for org_id, name in orgs],
                    },
                    indent=2,
                )
            )
        finally:
            await pool.close()
        with psycopg.connect(db.owner_dsn) as c:
            c.execute("""CREATE OR REPLACE FUNCTION ug_now() RETURNS timestamptz
              LANGUAGE sql STABLE AS $$ SELECT now() $$""")
            c.execute("DROP TABLE ug_test_clock")
        runtime.write_text(
            f"USAGEGATE_DATABASE_URL={dsn}\nUSAGEGATE_LISTEN_DATABASE_URL={dsn}\n"
            f"USAGEGATE_API_KEY_PEPPER={pepper}\n"
        )


if __name__ == "__main__":
    asyncio.run(main())
