import asyncio
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx

from usagegate_server.admission import Pool
from usagegate_server.auth import Principal, Scope
from usagegate_server.db.alerts import sync_failure
from usagegate_server.db.management import ManagementError, Row, admin, history
from usagegate_server.management.catalog import stage
from usagegate_server.management.models import Change, Snapshot

# Periodic import of validated, operator-supplied M2 artifacts.


@dataclass(frozen=True)
class Feed:
    primary: Path
    references: tuple[Path, ...]
    interval_seconds: int

    async def retrieve(self) -> Snapshot:
        remote = self.primary.with_suffix(".url")
        if not remote.exists():
            return await asyncio.to_thread(self.read)
        url = httpx.URL(remote.read_text().strip())
        if url.scheme != "https" or not url.host or url.userinfo:
            raise ValueError("Expected operator HTTPS catalog URL")
        maximum = 32 * 1024 * 1024
        content = bytearray()
        async with (
            httpx.AsyncClient(timeout=20, trust_env=False) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > maximum:
                    raise ValueError("Catalog too large")
                content.extend(chunk)
        return Snapshot(
            snapshot=content.decode(),
            references=[p.read_text() for p in self.references],
            reason="Scheduled pricing review",
        )

    def read(self) -> Snapshot:
        return Snapshot(
            snapshot=self.primary.read_text(),
            references=[p.read_text() for p in self.references],
            reason="Scheduled pricing review",
        )


async def synchronize(pool: Pool, who: Principal, feed: Feed) -> Row:
    attempt = str(uuid4())
    try:
        result = await stage(pool=pool, who=who, b=await feed.retrieve())
        status = {"candidate": result["fingerprint"]}
    except (ManagementError, OSError, ValueError, httpx.HTTPError) as exc:
        status = {"error": type(exc).__name__}
    async with admin(pool, who, permission=Scope.PRICING_ADMIN) as c:
        if "error" in status:
            await sync_failure(c, who.org_id, attempt)
        await history(
            c,
            who.org_id,
            who.key_id,
            "synchronization",
            attempt,
            body=Change(version=0, reason="Catalog import"),
            data=status,
        )
    return status


async def schedule(pool: Pool, who: Principal, feed: Feed) -> None:
    if feed.interval_seconds <= 0:
        raise ValueError("Invalid feed interval")
    while True:
        await synchronize(pool, who, feed)
        await asyncio.sleep(feed.interval_seconds)
