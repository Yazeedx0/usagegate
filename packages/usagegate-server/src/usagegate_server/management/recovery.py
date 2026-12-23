import asyncio
from uuid import UUID

from usagegate_core.events import AttemptOutcome, Fact, resolve
from usagegate_core.pricing.builtin import provider_catalog_ids
from usagegate_core.settlement import PricedAttempt, price_fact
from usagegate_server.admission import Pool
from usagegate_server.auth import Principal, Scope
from usagegate_server.db.management import (
    ManagementError,
    admin,
    current,
    history,
    serialize_catalog,
)
from usagegate_server.db.reconciliation import (
    coordinate_recovery,
    recover_price,
    recovery_source,
)
from usagegate_server.management.models import Change
from usagegate_server.management.prices import stack

# Reprice E1 only from the immutable provider fact and approved catalog pair.


class Recovery(Change):
    event: UUID
    expected_nano: int | None = None


async def recover(pool: Pool, who: Principal, rid: UUID, b: Recovery) -> str:
    async with admin(pool, who, permission=Scope.RECONCILIATION_ADMIN) as c:
        await serialize_catalog(c, who.org_id)
        row = await recovery_source(c, who.org_id, rid, b.event)
        base = await current(c, "active", "builtin")
        override = await current(c, "active", "organization")
        provider = row["provider"]
        catalog = await asyncio.to_thread(
            stack,
            provider if provider in provider_catalog_ids() else "",
            base["configuration"]["snapshot"] if base else None,
            override["configuration"]["snapshot"] if override else None,
        )
        fact = resolve(Fact.from_json_dict(row["payload"]))
        if fact.outcome is not AttemptOutcome.EXACT:
            raise ManagementError(409, "The reported usage is not exact")
        result = price_fact(catalog, fact)
        if not isinstance(result, PricedAttempt):
            raise ManagementError(409, "Still missing a price")
        if b.expected_nano is None:
            return str(result.settled_nano)
        if result.settled_nano != b.expected_nano:
            raise ManagementError(409, "Missing price or changed estimate")
        record = result.charge.record().to_json_dict()
        await recover_price(c, rid, b.event, record)
        await coordinate_recovery(c, who.org_id, who.key_id, row["provider"], row["created_at"])
        await history(
            c,
            who.org_id,
            who.key_id,
            "recovery",
            str(b.event),
            body=b,
            data={"reservation": str(rid), "record": record},
        )
        return str(result.settled_nano)
