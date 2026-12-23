from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql


def compare_plans(admin_dsn: str) -> dict[str, Any]:
    sections = Path(__file__).with_name("counter_plans.sql").read_text().split("-- MEASURE")
    reports: dict[str, Any] = {}
    with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.transaction(force_rollback=True):
        for stage, fixture in zip(("small", "grown", "analyzed"), sections[:-1], strict=True):
            conn.execute(sql.SQL(fixture))
            reports[stage] = {}
            for name in ("locking", "increment"):
                query = sql.SQL("""
                  EXPLAIN (ANALYZE, BUFFERS, TIMING ON) EXECUTE {}(
                    '00000000-0000-0000-0000-000000000001',
                    ARRAY[md5('1')::uuid,md5('2')::uuid,md5('3')::uuid],
                    ARRAY['','',''], ARRAY['lifetime','lifetime','lifetime'])
                """).format(sql.Identifier(name))
                reports[stage][name] = [r[0] for r in conn.execute(query)]
    return reports
