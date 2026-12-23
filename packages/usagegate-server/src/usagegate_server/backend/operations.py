import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field

from usagegate_server.admission import Pool
from usagegate_server.backend.access import Access
from usagegate_server.backend.jobs import Pull
from usagegate_server.backend.models import Input
from usagegate_server.db import jobs
from usagegate_server.db.alerts import deliver
from usagegate_server.db.management import current, history, tenant
from usagegate_server.management.models import Change
from usagegate_server.notifications import Email, Webhook

# Opt-in worker configuration. Transport secrets stay on the worker.


class Channel(Change):
    enabled: bool
    target: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class Destination(Input):
    target: str
    enabled: bool
    version: int


class Redrive(Input):
    channel: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    reason: str = Field(min_length=1, max_length=500)


class Stream(Input):
    account: UUID
    first: date
    source: Literal["openai", "anthropic", "bigquery", "aws", "csv", "google_export"]
    exclusive: Literal[True]
    complete: Literal[True]


class Schedule(Input):
    pricing: bool = False
    billing: list[Stream] = Field(default_factory=list)


async def configure(ctx: Access, body: Channel) -> int:
    async with ctx.transaction(admin=True) as (c, user):
        return await history(c, ctx.org, user.login, "channel", body.target, body=body)


async def dispatch(pool: Pool, org: UUID, folder: Path) -> None:
    async with tenant(pool, org) as c:
        targets = await jobs.channels(c)
    for item in targets:
        if not item["enabled"]:
            continue
        target = item["target"]

        async def send(payload: bytes, name: str = target) -> None:
            try:
                config = json.loads((folder / "channels" / f"{name}.json").read_text())
                if config["kind"] == "webhook":
                    await Webhook(config["url"], bytes.fromhex(config["secret"]))(payload)
                elif config["kind"] == "email":
                    await Email(config["relay"], config["sender"], config["recipient"])(payload)
                else:
                    raise OSError("Unknown channel")
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise OSError("Invalid channel") from exc

        await deliver(pool, org, target, send)


async def tick(pool: Pool, org: UUID, config: Schedule) -> None:
    if config.pricing:
        async with tenant(pool, org) as c:
            last = await jobs.schedule(c, org, "pricing")
            if not last or (last["status"] in ("done", "failed") and last["due"]):
                await jobs.enqueue(c, org, "scheduler", "pricing", {})
    for stream in config.billing:
        async with tenant(pool, org) as c:
            last = await jobs.schedule(c, org, "billing", stream.account)
            if last and last["status"] != "done":
                continue
            day = (
                date.fromisoformat(last["args"]["day"]) + timedelta(days=1)
                if last
                else stream.first
            )
            mapping = await current(c, "Account", str(stream.account))
            if not mapping or mapping["configuration"]["timezone"] != "UTC":
                continue
            until = datetime.combine(day, time(), UTC) + timedelta(
                days=1, hours=mapping["configuration"]["delay_hours"]
            )
            if datetime.now(UTC) < until:
                continue
            pull = Pull(
                account=stream.account,
                source=stream.source,
                day=day,
                exclusive=True,
                complete=True,
                version=0,
                revision=f"scheduled-{day}",
                reason="Scheduled billing import",
            )
            await jobs.enqueue(c, org, "scheduler", "billing", pull.model_dump(mode="json"))
