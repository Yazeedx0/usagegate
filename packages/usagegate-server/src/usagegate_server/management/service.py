from datetime import datetime
from typing import Literal
from uuid import UUID

from usagegate_server.admission import Pool
from usagegate_server.auth import Authenticator, Principal, Scope
from usagegate_server.db import customers
from usagegate_server.db.management import (
    Connection,
    Row,
    admin,
    archive,
    browse,
    change_budget,
    change_failure_policy,
    disable_key,
    history,
    insert_key,
    insert_node,
    node_admin,
    node_history,
    rename,
    revise,
)
from usagegate_server.management.models import (
    Account,
    Budget,
    BulkCustomers,
    Change,
    Create,
    Credential,
    CustomerChange,
    Estimate,
    NodePolicy,
    Organization,
    Plan,
    Policy,
    Project,
    Rename,
    Window,
)


def permission(resource: str) -> Scope:
    if resource in {"customers", "plans", "customer-nodes"}:
        return Scope.CUSTOMER_ADMIN
    if resource in {"credentials"}:
        return Scope.CREDENTIAL_ADMIN
    if resource in {"alerts", "deliveries", "redrives"}:
        return Scope.NOTIFICATION_ADMIN
    if resource in {"jobs"}:
        return Scope.OPERATIONS_ADMIN
    if resource in {"estimates"}:
        return Scope.RECONCILIATION_ADMIN
    return Scope.BUDGET_ADMIN


async def listing(
    *,
    pool: Pool,
    resource: str,
    who: Principal,
    q: str = "",
    limit: int = 100,
    offset: int = 0,
    order: Literal["asc", "desc"] = "desc",
) -> list[Row]:
    async with admin(pool, who, permission=permission(resource)) as c:
        return await browse(c, resource, q=q, limit=limit, offset=offset, order=order)


async def create(*, pool: Pool, node: UUID, b: Create, who: Principal) -> int:
    async with node_admin(pool, who, b.parent, permission=Scope.BUDGET_ADMIN) as c:
        await insert_node(c, who, node, b)
        return await history(c, who.org_id, who.key_id, "budget", str(node), body=b)


async def update(*, pool: Pool, node: UUID, b: Budget, who: Principal) -> int:
    async with node_admin(pool, who, node, permission=Scope.BUDGET_ADMIN) as c:
        return await change_budget(c, who.org_id, who.key_id, node, b)


async def settings(*, pool: Pool, target: UUID, b: Policy | Account, who: Principal) -> int:
    required = Scope.BUDGET_ADMIN if isinstance(b, Policy) else Scope.RECONCILIATION_ADMIN
    async with admin(pool, who, permission=required) as c:
        return await history(c, who.org_id, who.key_id, type(b).__name__, str(target), body=b)


async def revoke(c: Connection, who: Principal, key: str, b: Change) -> None:
    await disable_key(c, key)
    await history(c, who.org_id, who.key_id, "revocation", key, body=b, data={"revoked": True})


async def disable(*, pool: Pool, auth: Authenticator, key: str, b: Change, who: Principal) -> None:
    async with admin(pool, who, permission=Scope.CREDENTIAL_ADMIN) as c:
        await revoke(c, who, key, b)
    auth.evict(key)


async def issue(
    *, pool: Pool, auth: Authenticator, b: Credential, who: Principal
) -> dict[str, str]:
    async with admin(pool, who, permission=Scope.CREDENTIAL_ADMIN) as c:
        if b.replaces:
            await revoke(c, who, b.replaces, b)
        key, digest = auth.mint()
        await insert_key(c, who, key, digest, b)
        await history(c, who.org_id, who.key_id, "credential", key.key_id, body=b)
    if b.replaces:
        auth.evict(b.replaces)
    return {"key_id": key.key_id, "token": key.token}


async def organization(pool: Pool, who: Principal, body: Organization) -> int:
    async with admin(pool, who, permission=Scope.BUDGET_ADMIN) as c:
        await rename(c, body.name)
        return await history(c, who.org_id, who.key_id, "organization", str(who.org_id), body=body)


async def project(pool: Pool, who: Principal, identifier: UUID, body: Project) -> int:
    command = Create(
        name=body.name,
        parent=body.parent,
        selector={"project": str(identifier)},
        limit_nano=body.limit_nano,
        reason=body.reason,
    )
    return await create(pool=pool, node=identifier, b=command, who=who)


async def edit(pool: Pool, who: Principal, node: UUID, body: Change) -> int:
    async with node_admin(pool, who, node, permission=Scope.BUDGET_ADMIN) as c:
        if isinstance(body, Window | Rename):
            return await revise(c, who, node, body)
        return await archive(c, who, node, body)


async def failure_policy(pool: Pool, who: Principal, node: UUID, body: NodePolicy) -> int:
    async with node_admin(pool, who, node, permission=Scope.BUDGET_ADMIN) as c:
        return await change_failure_policy(c, who, node, body)


async def plan(pool: Pool, who: Principal, plan_id: UUID, b: Plan) -> int:
    async with admin(pool, who, permission=Scope.CUSTOMER_ADMIN) as c:
        return await customers.put_plan(c, who.org_id, who.key_id, plan_id, b)


async def customer(pool: Pool, who: Principal, external_id: str, b: CustomerChange) -> int:
    async with admin(pool, who, permission=Scope.CUSTOMER_ADMIN) as c:
        return await customers.put_customer(c, who.org_id, who.key_id, external_id, b)


async def bulk_customers(pool: Pool, who: Principal, b: BulkCustomers) -> Row:
    async with admin(pool, who, permission=Scope.CUSTOMER_ADMIN) as c:
        return await customers.bulk_customers(c, who.org_id, who.key_id, b)


async def customer_detail(pool: Pool, who: Principal, external_id: str) -> Row:
    async with admin(pool, who, permission=Scope.CUSTOMER_ADMIN) as c:
        return await customers.detail(c, external_id)


async def customer_usage(
    pool: Pool,
    who: Principal,
    external_id: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Row:
    async with admin(pool, who, permission=Scope.CUSTOMER_ADMIN) as c:
        return await customers.usage(c, external_id, start=start, end=end)


async def budget_history(pool: Pool, who: Principal, node: UUID) -> Row:
    async with node_admin(pool, who, node, permission=Scope.BUDGET_ADMIN) as c:
        return await node_history(c, node)


async def record_estimate(pool: Pool, who: Principal, rid: UUID, b: Estimate) -> str:
    async with admin(pool, who, permission=Scope.RECONCILIATION_ADMIN) as c:
        return await customers.record_estimate(c, who.org_id, who.key_id, rid, b)
