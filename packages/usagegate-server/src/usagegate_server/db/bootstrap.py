from dataclasses import dataclass

import psycopg
from psycopg import sql

# Cluster-level setup that a migration cannot do (roles are global objects). Run once per
# database by a superuser or a CREATEROLE administrator, before `usagegate-server migrate`.
#
# Roles (ADR-0015, DATA_MODEL §2.1):
#   usagegate_owner  owns the schema, tables and functions; runs migrations. Not a superuser.
#   usagegate_app    API and workers. NOSUPERUSER NOBYPASSRLS, not an owner: row-level security
#                     always applies to it.

SCHEMA = "usagegate"
OWNER_ROLE = "usagegate_owner"
APP_ROLE = "usagegate_app"
APP_ROLE_LIMITS = {
    "statement_timeout": "5s",
    "idle_in_transaction_session_timeout": "10s",
    # Role-level, not session SET: this also survives transaction-mode pooling.
    "default_transaction_isolation": "read committed",
}


@dataclass(frozen=True, slots=True)
class RolePasswords:
    owner: str
    app: str


def bootstrap(admin_conninfo: str, database: str, passwords: RolePasswords) -> None:
    """Create (or update) the roles and the schema. Idempotent."""
    with psycopg.connect(admin_conninfo, autocommit=True) as conn:
        for role, password in ((OWNER_ROLE, passwords.owner), (APP_ROLE, passwords.app)):
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            verb = sql.SQL("ALTER") if exists else sql.SQL("CREATE")
            conn.execute(
                sql.SQL(
                    "{} ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "
                    "NOREPLICATION PASSWORD {}"
                ).format(verb, sql.Identifier(role), sql.Literal(password))
            )
        db = sql.Identifier(database)
        owner = sql.Identifier(OWNER_ROLE)
        app = sql.Identifier(APP_ROLE)
        schema = sql.Identifier(SCHEMA)
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(db, owner, app))
        conn.execute(
            sql.SQL("CREATE SCHEMA IF NOT EXISTS {} AUTHORIZATION {}").format(schema, owner)
        )
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM PUBLIC"))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, app))
        # Role-level defaults (not session SET, so they also hold behind PgBouncer in
        # transaction mode): name resolution, and bounded statement and idle-transaction time.
        for identifier in (owner, app):
            conn.execute(
                sql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path = {}").format(
                    identifier, db, schema
                )
            )
        for setting, value in APP_ROLE_LIMITS.items():
            conn.execute(
                sql.SQL("ALTER ROLE {} IN DATABASE {} SET {} = {}").format(
                    app, db, sql.Identifier(setting), sql.Literal(value)
                )
            )
