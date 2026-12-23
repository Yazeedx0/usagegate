from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from usagegate_server.db import analytics
from usagegate_server.db.management import Connection, ManagementError, Row

PAGES = {
    "overview": "Overview",
    "analytics": "Analytics",
    "budgets": "Budgets",
    "providers": "Pricing",
    "requests": "Requests",
    "ledger": "Ledger",
    "entries": "Postings",
    "uncertain": "Uncertain",
    "unpriced": "Unpriced",
    "reconciliation": "Reconciliation",
    "credentials": "API keys",
    "health": "System health",
    "findings": "Counter audit",
    "holds": "Active holds",
    "alerts": "Alerts",
    "deliveries": "Delivery history",
    "audit": "Activity",
    "agent": "FinOps agent",
}


def usd(nano: int) -> str:
    amount = Decimal(nano) / 10**9
    return f"${amount:,.2f}" if not nano or abs(nano) >= 10**7 else f"${amount:.9f}".rstrip("0")


def metrics(data: Row, days: int, node: Row) -> Row:
    today = datetime.now(UTC).date()
    first = today - timedelta(days=days - 1)
    series = (
        {f"{h:02}:00": 0 for h in range(24)}
        if days == 1
        else {str(first + timedelta(days=i)): 0 for i in range(days)}
    )
    models: Counter[str] = Counter()
    previous = provisional = 0
    for row in data["rows"]:
        if row["day"] < first:
            previous += row["amount"]
        elif row["day"] <= today:
            series[f"{row['hr']:02}:00" if days == 1 else str(row["day"])] += row["amount"]
            models[row["provider"] + " / " + row["model"]] += row["amount"]
            provisional += row["provisional"]
    total = sum(series.values())
    counters = data["counters"]
    remaining = sum(r["remaining"] for r in counters) if counters else node["limit_nano"]
    completed = list(series.values())[:-1] if days > 1 else []
    outlook = forecast(completed, remaining)
    return {
        "forecast": outlook,
        "total": total,
        "previous": previous,
        "series": series,
        "peak": max(1, *series.values()),
        "models": models.most_common(10),
        "provisional": provisional,
        "remaining": remaining,
        "uncertain": sum(r["uncertain_nano"] for r in counters),
        "held": sum(r["held_nano"] for r in counters),
        "rows": data["rows"],
    }


async def view(c: Connection, *, page: str, node: UUID | None, days: int, q: str) -> Row:
    if page not in PAGES:
        raise ManagementError(404, "Unknown page")
    options = await analytics.nodes(c)
    chosen = (
        next((r for r in options if r["node_id"] == node), None)
        if node
        else next(iter(options), None)
    )
    if node and not chosen:
        raise ManagementError(404, "Unknown node")
    context: Row = {"page": page, "nodes": options, "node": chosen, "days": days, "q": q}
    if page in ("overview", "analytics", "agent"):
        if chosen:
            if page in ("agent", "analytics"):
                context["drivers"] = await analytics.drivers(c, chosen["node_id"], days)
            context.update(
                metrics(await analytics.summary(c, chosen["node_id"], days), days, chosen)
            )
    else:
        context["records"] = await analytics.records(c, page, q)
    return context


def forecast(history: list[int], remaining: int) -> str:
    minimum_days = 7
    if len(history) < minimum_days or sum(x > 0 for x in history) < minimum_days:
        return "At least seven active, complete days are needed for an estimate."
    pace = sum(history) // len(history)
    if not pace:
        return "Insufficient spending history."
    duration = max(0, remaining) // pace
    return (
        f"Estimated {duration} full days at {usd(pace)} per day across "
        f"{len(history)} previous days. Assumes unchanged usage, no reset or new credits. "
        f"Daily range {usd(min(history))} to {usd(max(history))}. Missing days count as zero."
    )
