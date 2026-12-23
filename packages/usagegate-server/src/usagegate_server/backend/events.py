import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator

from usagegate_server.backend.access import Access
from usagegate_server.db.events import revision
from usagegate_server.db.management import ManagementError

# Invalidation stream. Poll only while the client is ready for another frame.


def frame(event: str, data: object, identifier: str = "") -> str:
    payload = json.dumps(data, default=str, ensure_ascii=False)
    prefix = f"id: {identifier}\n" if identifier else ""
    return f"{prefix}event: {event}\ndata: {payload}\n\n"


async def updates(ctx: Access, last: str) -> AsyncGenerator[str]:
    previous = None
    while True:
        try:
            async with ctx.transaction() as (c, _):
                snapshot = await revision(c)
        except ManagementError:
            yield frame("revoked", {})
            return
        digest = hashlib.sha256(
            json.dumps(snapshot, default=str, sort_keys=True).encode()
        ).hexdigest()
        if digest != last:
            changed = [
                key for key, val in snapshot.items() if previous is None or previous[key] != val
            ]
            yield frame("invalidate", {"resources": changed}, digest)
            last = digest
        else:
            yield ": heartbeat\n\n"
        previous = snapshot
        await asyncio.sleep(5)
