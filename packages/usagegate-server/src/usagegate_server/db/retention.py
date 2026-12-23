import gzip
import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import psycopg
from psycopg.rows import dict_row

# Retention (ADR-0024): bounded, resumable batches run by the schema owner. The application role
# cannot delete anything; it can only plan (dry run) and bring archived requests back.

BATCH: Final = 500
DEFAULTS: Final = {"enabled": False, "inbox_days": 90, "request_days": 400, "archive_days": None}


@dataclass(frozen=True, slots=True, kw_only=True)
class RetentionPolicy:
    enabled: bool
    inbox_days: int
    request_days: int
    archive_days: int | None


@contextmanager
def _owner(dsn: str) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        yield conn


@contextmanager
def _transaction(
    conn: psycopg.Connection[dict[str, Any]], org: uuid.UUID | None = None
) -> Iterator[None]:
    with conn.transaction():
        # Retention gives way to admission and settlement, never the other way round.
        conn.execute("SET LOCAL lock_timeout = '2s'")
        if org is not None:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(org),))
        yield


def set_policy(
    dsn: str, org: uuid.UUID, policy: RetentionPolicy, *, actor: str, reason: str
) -> None:
    with _owner(dsn) as conn, _transaction(conn):
        conn.execute(
            "SELECT ug_set_retention(%s,%s,%s,%s,%s,%s,%s)",
            (
                org,
                policy.enabled,
                policy.inbox_days,
                policy.request_days,
                policy.archive_days,
                actor,
                reason,
            ),
        )


def status(dsn: str, org: uuid.UUID) -> dict[str, Any]:
    """The policy in force, the last runs and a dry run of the next one. Changes nothing."""
    with _owner(dsn) as conn, _transaction(conn, org):
        policy = conn.execute(
            "SELECT enabled,inbox_days,request_days,archive_days FROM retention_policies"
        ).fetchone()
        log = conn.execute(
            "SELECT at,actor,action,detail FROM retention_log ORDER BY entry_id DESC LIMIT 20"
        ).fetchall()
        plan = conn.execute("SELECT * FROM ug_retention_plan(%s)", (org,)).fetchall()
    return {"policy": policy or DEFAULTS, "plan": plan, "log": log}


def run(dsn: str, org: uuid.UUID | None = None, *, batch: int = BATCH) -> dict[str, dict[str, int]]:
    """One pass for every organization whose policy is enabled, or for one of them.

    Every batch commits on its own. An interrupted pass leaves complete batches behind and the
    next one continues.
    """
    result: dict[str, dict[str, int]] = {}
    with _owner(dsn) as conn:
        known = [row["id"] for row in conn.execute("SELECT ug_worker_orgs() AS id").fetchall()]
        for tenant in known if org is None else [org]:
            with _transaction(conn, tenant):
                enabled = conn.execute(
                    "SELECT FROM retention_policies WHERE org_id=%s AND enabled", (tenant,)
                ).fetchone()
            if enabled is None:
                continue
            counts = dict.fromkeys(("requests", "facts", "dropped"), 0)
            for name, step in (
                ("requests", "ug_archive_requests"),
                ("facts", "ug_archive_facts"),
                ("dropped", "ug_drop_archive"),
            ):
                while True:
                    with _transaction(conn):
                        row = conn.execute(f"SELECT {step}(%s,%s) AS n", (tenant, batch)).fetchone()
                    if row is None or not row["n"]:
                        break
                    counts[name] += row["n"]
            result[str(tenant)] = counts
        with _transaction(conn):
            conn.execute("SELECT ug_drop_empty_archive_partitions()")
    return result


def restore(dsn: str, org: uuid.UUID, ids: list[uuid.UUID], *, reason: str) -> int:
    with _owner(dsn) as conn, _transaction(conn):
        row = conn.execute(
            "SELECT ug_restore_requests(%s,%s,%s) AS n", (org, ids, reason)
        ).fetchone()
    return int(row["n"]) if row else 0


def export(dsn: str, org: uuid.UUID, target: Path) -> dict[str, Any]:
    """Write the archived requests of one organization to a gzip file of JSON lines.

    Each line carries the digest that the database verified, so a copy can be checked line by
    line. The file is complete or absent: it is written under another name first.
    """
    partial = target.with_name(target.name + ".partial")
    count = 0
    with (
        _owner(dsn) as conn,
        _transaction(conn, org),
        partial.open("xb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as packed,
        conn.cursor(name="archive") as cursor,
    ):
        cursor.execute(
            """SELECT reservation_id,created_at,archived_at,detail::text AS detail,
                    encode(digest,'hex') AS digest
                FROM request_archive WHERE org_id=%s ORDER BY created_at,reservation_id""",
            (org,),
        )
        for row in cursor:
            if hashlib.sha256(row["detail"].encode()).hexdigest() != row["digest"]:
                raise RuntimeError(f"the archive of {row['reservation_id']} is damaged")
            line = json.dumps(row, default=str, sort_keys=True, ensure_ascii=False)
            packed.write(line.encode() + b"\n")
            count += 1
    partial.replace(target)
    return {
        "file": str(target),
        "requests": count,
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
    }
