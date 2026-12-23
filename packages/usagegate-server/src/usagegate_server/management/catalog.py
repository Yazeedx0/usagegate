import asyncio
from datetime import UTC, datetime

from usagegate_core.pricing import (
    PricingError,
    builtin_catalog,
    catalog_fingerprint,
    cross_check,
    diff_catalogs,
    dumps_catalog,
    loads_catalog,
)
from usagegate_server.admission import Pool
from usagegate_server.auth import Principal, Scope
from usagegate_server.db.management import (
    ManagementError,
    Row,
    admin,
    current,
    history,
    serialize_catalog,
)
from usagegate_server.management.models import Change, Snapshot
from usagegate_server.management.prices import validate_pair


async def stage(*, pool: Pool, b: Snapshot, who: Principal) -> Row:
    async with admin(pool, who, permission=Scope.PRICING_ADMIN) as c:
        try:
            proposed = loads_catalog(b.snapshot)
            if proposed.organization_id not in (None, str(who.org_id)):
                raise ManagementError(403, "Wrong catalog owner")
            layer = proposed.layer.value
            active = await current(c, "active", layer)
            old = (
                loads_catalog(active["configuration"]["snapshot"]) if active else builtin_catalog()
            )
            now = datetime.now(UTC)
            changes = diff_catalogs(old, proposed, as_of=now)
            conflicts = cross_check(proposed, [loads_catalog(s) for s in b.references], at=now)
        except PricingError as exc:
            raise ManagementError(422, "Invalid catalog") from exc
        digest = catalog_fingerprint(proposed)
        existing = await current(c, "candidate", digest)
        if existing:
            return {
                key: value for key, value in existing["configuration"].items() if key != "snapshot"
            }
        report = {
            "fingerprint": digest,
            "layer": layer,
            "conflicts": [str(x) for x in conflicts],
            "changes": [(x.subject, x.reason, x.requires_approval) for x in changes],
            "requires_approval": True,
        }
        await history(
            c,
            who.org_id,
            who.key_id,
            "candidate",
            digest,
            body=b,
            data={**report, "snapshot": dumps_catalog(proposed, compact=True)},
        )
        return report


async def activate(*, pool: Pool, digest: str, b: Change, who: Principal) -> int:
    async with admin(pool, who, permission=Scope.PRICING_ADMIN) as c:
        row = await current(c, "candidate", digest)
        if not row:
            raise ManagementError(404, "Unknown candidate")
        config = row["configuration"]
        await serialize_catalog(c, who.org_id)
        if await current(c, "rejected", digest):
            raise ManagementError(409, "Rejected snapshot")
        pair = {config["layer"]: config["snapshot"]}
        other = "organization" if config["layer"] == "builtin" else "builtin"
        active = await current(c, "active", other)
        if active:
            pair[other] = active["configuration"]["snapshot"]
        try:
            await asyncio.to_thread(validate_pair, pair.get("builtin"), pair.get("organization"))
        except PricingError as exc:
            raise ManagementError(422, "Incompatible catalog layers") from exc
        return await history(
            c, who.org_id, who.key_id, "active", config["layer"], body=b, data=config
        )


async def reject(pool: Pool, who: Principal, digest: str, b: Change) -> int:
    async with admin(pool, who, permission=Scope.PRICING_ADMIN) as c:
        await serialize_catalog(c, who.org_id)
        candidate = await current(c, "candidate", digest)
        if not candidate:
            raise ManagementError(404, "Unknown candidate")
        active = await current(c, "active", candidate["configuration"]["layer"])
        if active and active["configuration"]["fingerprint"] == digest:
            raise ManagementError(409, "Roll back before rejecting an active snapshot")
        return await history(c, who.org_id, who.key_id, "rejected", digest, body=b)
