from usagegate_server.backend.models import Identity, SearchResult
from usagegate_server.db.management import Connection

# Bounded organization-scoped resource discovery for the console command surface.


async def search(c: Connection, user: Identity, query: str, limit: int) -> list[SearchResult]:
    """Search indexed identifiers and bounded name prefixes; never scan request JSON."""
    needle = query.strip()
    results: list[SearchResult] = []
    budget_rows = await (
        await c.execute(
            """select node_id,name from budget_nodes
            where valid_to is null
              and (name ilike %s or node_id::text=%s)
              and (%s::uuid is null or node_id in (
                with recursive tree as (
                  select %s::uuid node_id
                  union
                  select n.node_id from budget_nodes n join tree t on n.parent_id=t.node_id
                  where n.valid_to is null
                ) select node_id from tree))
            order by name,node_id limit %s""",
            (needle + "%", needle, user.subtree, user.subtree, limit),
        )
    ).fetchall()
    results.extend(
        SearchResult(
            kind="budget",
            identifier=str(row["node_id"]),
            label=row["name"],
            detail="Budget node",
        )
        for row in budget_rows
    )
    if user.role != "admin":
        return sorted(results, key=lambda item: (item.kind, item.label))[:limit]

    request_rows = await (
        await c.execute(
            """select reservation_id,logical_call_id,provider,model_requested
            from reservations
            where kind='call' and (reservation_id::text=%s or logical_call_id=%s)
            order by created_at desc,reservation_id desc limit %s""",
            (needle, needle, limit),
        )
    ).fetchall()
    results.extend(
        SearchResult(
            kind="request",
            identifier=str(row["reservation_id"]),
            label=str(row["logical_call_id"] or row["reservation_id"]),
            detail=f"{row['provider']} · {row['model_requested']}",
        )
        for row in request_rows
    )
    customer_rows = await (
        await c.execute(
            """select external_id,plan_id,status from customers
            where external_id ilike %s order by external_id limit %s""",
            (needle + "%", limit),
        )
    ).fetchall()
    results.extend(
        SearchResult(
            kind="customer",
            identifier=row["external_id"],
            label=row["external_id"],
            detail=f"{row['plan_id']} · {row['status']}",
        )
        for row in customer_rows
    )
    return sorted(results, key=lambda item: (item.kind, item.label))[:limit]
