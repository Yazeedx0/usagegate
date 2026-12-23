from alembic import context
from sqlalchemy import create_engine, pool

# Migrations are plain SQL executed as usagegate_owner (never as the application role).
# The URL is passed programmatically by usagegate_server.db.migrate.

_url = context.config.get_main_option("sqlalchemy.url")
if not _url:
    raise RuntimeError("sqlalchemy.url is not configured")

engine = create_engine(_url, poolclass=pool.NullPool)
with engine.connect() as connection:
    context.configure(
        connection=connection,
        version_table_schema="usagegate",
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
