import asyncio
import json
import os
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
import psycopg
from pydantic import Field

from usagegate_server.admission import Pool
from usagegate_server.auth import AuthenticationError, Authenticator, AuthorizationError, Scope
from usagegate_server.backend.access import Access
from usagegate_server.billing.cloud import fetch
from usagegate_server.billing.evidence import Invoice
from usagegate_server.billing.service import reconcile
from usagegate_server.billing.sources import Reports, google_export, read_csv
from usagegate_server.db import jobs
from usagegate_server.db.management import ManagementError, Row, current, history, tenant
from usagegate_server.management.models import Change
from usagegate_server.management.sync import Feed, synchronize


class Pull(Change):
    account: UUID
    day: date
    source: Literal["openai", "anthropic", "google_export", "csv", "bigquery", "aws"]
    revision: str = Field(min_length=1, max_length=128)
    exclusive: Literal[True]
    complete: Literal[True]


class State(Change):
    state: Literal["acknowledged", "resolved"]


def validate_source(pull: Pull, config: Row) -> None:
    expected = {
        "openai": "openai",
        "anthropic": "anthropic",
        "bigquery": "google",
        "google_export": "google",
        "aws": "bedrock",
    }.get(pull.source)
    if expected and (config["provider"] != expected or config["timezone"] != "UTC"):
        raise ManagementError(422, "API reports require matching UTC account")


async def submit(ctx: Access, pull: Pull | None) -> UUID:
    async with ctx.transaction(admin=True) as (c, user):
        if pull:
            mapping = await current(c, "Account", str(pull.account))
            if not mapping:
                raise ManagementError(404, "Unknown billing account")
            validate_source(pull, mapping["configuration"])
        return await jobs.enqueue(
            c,
            ctx.org,
            "user:" + user.login,
            "billing" if pull else "pricing",
            pull.model_dump(mode="json") if pull else {},
        )


async def mark(ctx: Access, identifier: UUID, body: State) -> int:
    async with ctx.transaction(admin=True) as (c, user):
        await jobs.acknowledge(c, identifier)
        return await history(c, ctx.org, user.login, "alert_state", str(identifier), body=body)


async def evidence(folder: Path, pull: Pull, external_id: str) -> Invoice:
    start = datetime.combine(pull.day, time(), UTC)
    end = start + timedelta(days=1)
    source = folder / str(pull.account)
    if pull.source in ("bigquery", "aws"):
        config = json.loads((source / "cloud.json").read_text())
        if config["account" if pull.source == "aws" else "project"] != external_id:
            raise ValueError("Account mismatch")
        try:
            lines = await asyncio.to_thread(fetch, pull.source, pull.day, config)
        except Exception as exc:
            raise ValueError("Cloud report unavailable") from exc
    elif pull.source == "csv":
        lines = list(read_csv((source / f"{pull.day}.csv").read_text()))
    elif pull.source == "google_export":
        lines = list(google_export(json.loads((source / f"{pull.day}.json").read_text())))
    else:
        lines = []
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            reports = Reports(
                client,
                "openai" if pull.source == "openai" else "anthropic",
                (source / "key").read_text().strip(),
            )
            async for bucket in reports.buckets(start, end):
                for item in bucket["results"]:
                    lines.append(reports.cost(item, f"{pull.day}/{len(lines)}"))
    return Invoice.model_validate({**pull.model_dump(exclude={"source"}), "lines": lines})


async def perform(pool: Pool, org: UUID, job: Row) -> Row:
    folder = Path(os.getenv("USAGEGATE_IMPORT_ROOT", "/run/imports")) / str(org)
    auth = Authenticator(pool, bytes.fromhex(os.environ["USAGEGATE_API_KEY_PEPPER"]))
    who = await auth.authenticate((folder / "admin").read_text().strip(), Scope.ADMIN)
    if who.org_id != org or who.subtree:
        raise ManagementError(403, "Invalid worker mapping")
    if job["kind"] == "pricing":
        return await synchronize(
            pool, who, Feed(folder / "prices.json", tuple(folder.glob("ref-*.json")), 3600)
        )
    pull = Pull.model_validate(job["args"])
    async with tenant(pool, org) as c:
        account = await current(c, "Account", str(pull.account))
        if not account:
            raise ValueError("Unknown account")
        validate_source(pull, account["configuration"])
    invoice = await evidence(folder, pull, account["configuration"]["external_id"])
    return await reconcile(pool, who, invoice, expected_mapping=account["configuration"])


async def process(pool: Pool, org: UUID) -> None:
    async with tenant(pool, org) as c:
        job = await jobs.claim(c)
    if job:
        try:
            result = await asyncio.wait_for(perform(pool, org, job), timeout=180)
        except (
            psycopg.Error,
            OSError,
            ValueError,
            ManagementError,
            AuthenticationError,
            AuthorizationError,
            httpx.HTTPError,
            KeyError,
            TypeError,
        ) as exc:
            # Provider errors can contain secrets. Persist only a sanitized category.
            result = {"error": type(exc).__name__}
        async with tenant(pool, org) as c:
            await jobs.finish(c, job, result)
