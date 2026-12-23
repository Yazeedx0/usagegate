import asyncio
from datetime import datetime

from pydantic import Field

from usagegate_core.pricing import BillableUsage, PricingContext, PricingError
from usagegate_server.backend.access import Access
from usagegate_server.backend.models import Input, Period
from usagegate_server.db import access, reports
from usagegate_server.db.management import ManagementError, Row, current
from usagegate_server.management.prices import stack

# Read-only counterfactual pricing. Never write simulated results to the ledger.


class Scenario(Input):
    period: Period
    target_model: str | None = Field(default=None, min_length=1, max_length=256)


class Estimate(Input):
    compared_attempts: int
    excluded_attempts: int
    original_nano: str
    simulated_nano: str
    savings_nano: str | None
    assumption: str


def calculate(
    rows: list[Row], target: str | None, builtin: str | None, override: str | None
) -> Estimate:
    original = simulated = compared = 0
    for row in rows:
        item = row["pricing"]
        quantities = dict(item["quantities"])
        if target is None:
            cached = quantities.pop("input.cache_read.text", 0)
            if not cached:
                continue
            quantities["input.text"] = quantities.get("input.text", 0) + cached
        context = PricingContext.of(
            item["provider"],
            target or item["model"],
            datetime.fromisoformat(item["occurred_at"]),
            attributes=item["attributes"],
            requested=item["requested"],
        )
        try:
            charge = stack(item["provider"], builtin, override).price(
                BillableUsage.of(quantities), context
            )
        except PricingError:
            continue
        original += item["settled_nanos"]
        simulated += charge.settlement().rounded.nanos
        compared += 1
    return Estimate(
        compared_attempts=compared,
        excluded_attempts=len(rows) - compared,
        original_nano=str(original),
        simulated_nano=str(simulated),
        savings_nano=str(original - simulated if target else simulated - original)
        if compared
        else None,
        assumption=(
            "Same provider, quantities and attributes on " + target
            if target
            else "Replace cached text reads with ordinary text input"
        )
        + ". Exact attempts only. Active catalog evaluated at usage time.",
    )


async def simulate(ctx: Access, scenario: Scenario) -> Estimate:
    maximum = 2000
    async with ctx.transaction(scoped=True) as (c, user):
        await access.authorize_node(c, user, scenario.period.node)
        rows = await reports.priced_attempts(c, scenario.period)
        if len(rows) > maximum:
            raise ManagementError(422, "Narrow the period to 2000 priced attempts")
        base = await current(c, "active", "builtin")
        override = await current(c, "active", "organization")
    return await asyncio.to_thread(
        calculate,
        rows,
        scenario.target_model,
        base["configuration"]["snapshot"] if base else None,
        override["configuration"]["snapshot"] if override else None,
    )
