import asyncio
import json
import zlib
from collections.abc import Mapping
from typing import Any

from fastapi import Request

from usagegate_core.events import AttemptOutcome, Fact, FactKind, resolve
from usagegate_core.pricing.engine import CatalogStack
from usagegate_core.settlement import price_fact
from usagegate_core.spool import MAX_BATCH, MAX_BYTES
from usagegate_server.admission import Pool
from usagegate_server.auth import Principal
from usagegate_server.db.errors import PricesChangedError
from usagegate_server.db.inbox import persist
from usagegate_server.pricing import ATTEMPTS, PriceBook


class BatchSizeError(Exception):
    pass


async def read_batch(request: Request) -> bytes:
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_BYTES + 1024:
            raise BatchSizeError
        body.extend(part)
    encoding = request.headers.get("content-encoding", "identity").lower()
    if encoding == "gzip":
        decoder = zlib.decompressobj(31)
        raw = decoder.decompress(body, MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise BatchSizeError
        if not decoder.eof or decoder.unused_data:
            raise ValueError("invalid gzip")
        return raw
    if encoding != "identity":
        raise ValueError("unsupported encoding")
    if len(body) > MAX_BYTES:
        raise BatchSizeError
    return bytes(body)


def read(raw: bytes) -> list[Fact]:
    """The facts of one batch, with the usage and outcome that their reports prove."""
    data = json.loads(raw)
    if not isinstance(data, list) or not 1 <= len(data) <= MAX_BATCH:
        raise ValueError("expected a bounded batch")
    facts = [Fact.from_json_dict(item) for item in data]
    for i, fact in enumerate(facts):
        if fact.instance_id != facts[0].instance_id or fact.local_seq != facts[0].local_seq + i:
            raise ValueError("non-contiguous batch")
        if fact.kind == FactKind.RESERVATION_SETTLED and not isinstance(data[i].get("tags"), dict):
            raise ValueError("invalid tags")
        if fact.evidence and fact.evidence.spool_instance_id != fact.instance_id:
            raise ValueError("foreign proof")
        if fact.report is not None and fact.outcome is not AttemptOutcome.REPORTED:
            raise ValueError("what a report proves is decided here")
    return facts


def prepare(facts: list[Fact], stacks: Mapping[str, CatalogStack]) -> list[dict[str, Any]]:
    """The rows to store: each fact as it is applied, under the identity it was sent with."""
    rows = []
    for fact in facts:
        applied = resolve(fact)
        price = None
        if applied.usage is not None:
            price = price_fact(stacks[applied.usage.provider], applied)
        payload = applied.to_json_dict()
        if "\\u0000" in json.dumps(payload):
            raise ValueError("NUL in fact")
        rows.append(
            {
                "payload": payload,
                "hash": fact.payload_hash().hex(),
                "priced": price.to_json_dict() if price else None,
            }
        )
    return rows


def _providers(facts: list[Fact]) -> set[str]:
    return {f.usage.provider for f in facts if f.usage is not None} | {
        f.report.report.provider for f in facts if f.report is not None
    }


async def ingest(
    pool: Pool, who: Principal, raw: bytes, *, book: PriceBook | None = None
) -> dict[str, str | int]:
    """Interpret, price and store one batch. ``book`` keeps prices in memory between batches."""
    book = book or PriceBook(pool)
    facts = await asyncio.to_thread(read, raw)
    providers = _providers(facts)
    for remaining in reversed(range(ATTEMPTS)):
        revision = None
        stacks = {}
        if providers:
            prices = await book.prices(who.org_id)
            revision = prices.revision
            stacks = {name: await book.stack(who.org_id, prices, name) for name in providers}
        rows = await asyncio.to_thread(prepare, facts, stacks)
        try:
            return await persist(pool, who, facts, rows, prices=revision)
        except PricesChangedError:
            book.forget(who.org_id)
            if not remaining:
                raise
    raise AssertionError("unreachable")
