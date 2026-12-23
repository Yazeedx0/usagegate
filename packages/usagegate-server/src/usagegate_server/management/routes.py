from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from usagegate_server.admission import Pool
from usagegate_server.auth import Authenticator, Principal
from usagegate_server.backend.contracts import Candidate, Reconciliation
from usagegate_server.billing.evidence import Combined, Invoice, WriteOff
from usagegate_server.billing.service import combined, reconcile, resolve
from usagegate_server.db.errors import OverloadedError
from usagegate_server.db.management import ManagementError, Row
from usagegate_server.management import catalog, recovery, service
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
    Snapshot,
    Window,
)


def register(app: FastAPI, pool: Pool, auth: Authenticator, guard: Any) -> None:

    @app.exception_handler(ManagementError)
    async def failure(_request: Request, error: ManagementError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=error.status)

    @app.exception_handler(OverloadedError)
    @app.exception_handler(PoolTimeout)
    async def busy(_request: Request, error: Exception) -> JSONResponse:
        """Too much is waiting for the database. Nothing was attempted."""
        status = 429 if isinstance(error, OverloadedError) else 503
        return JSONResponse(
            {"detail": "The server is busy"}, status_code=status, headers={"Retry-After": "1"}
        )

    @app.get("/v1/manage/{resource}")
    async def listing(
        *,
        resource: str,
        who: Principal = guard,
        q: str = "",
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        order: Literal["asc", "desc"] = "desc",
    ) -> list[Row]:
        return await service.listing(
            pool=pool, resource=resource, who=who, q=q, limit=limit, offset=offset, order=order
        )

    @app.post("/v1/manage/budgets/{node}")
    async def create(node: UUID, b: Create, who: Principal = guard) -> int:
        return await service.create(pool=pool, node=node, b=b, who=who)

    @app.put("/v1/manage/budgets/{node}")
    async def update(node: UUID, b: Budget, who: Principal = guard) -> int:
        return await service.update(pool=pool, node=node, b=b, who=who)

    @app.put("/v1/manage/settings/{target}")
    async def settings(target: UUID, b: Policy | Account, who: Principal = guard) -> int:
        return await service.settings(pool=pool, target=target, b=b, who=who)

    @app.post("/v1/manage/credentials/{key}/revoke")
    async def disable(key: str, b: Change, who: Principal = guard) -> None:
        return await service.disable(pool=pool, auth=auth, key=key, b=b, who=who)

    @app.post("/v1/manage/credentials")
    async def issue(b: Credential, who: Principal = guard) -> dict[str, str]:
        return await service.issue(pool=pool, auth=auth, b=b, who=who)

    @app.post("/v1/manage/catalog/stage", response_model=Candidate)
    async def stage(b: Snapshot, who: Principal = guard) -> Row:
        return await catalog.stage(pool=pool, b=b, who=who)

    @app.post("/v1/manage/catalog/{digest}/approve")
    async def activate(digest: str, b: Change, who: Principal = guard) -> int:
        return await catalog.activate(pool=pool, digest=digest, b=b, who=who)

    @app.post("/v1/manage/reconciliation", response_model=Reconciliation)
    async def run(invoice: Invoice, who: Principal = guard) -> Row:
        return await reconcile(pool, who, invoice)

    @app.post("/v1/manage/reservations/{rid}/writeoff")
    async def write_off(rid: UUID, command: WriteOff, who: Principal = guard) -> int:
        return await resolve(pool, who, rid, command)

    @app.put("/v1/manage/organization")
    async def rename(body: Organization, who: Principal = guard) -> int:
        return await service.organization(pool, who, body)

    @app.post("/v1/manage/projects/{identifier}")
    async def project(identifier: UUID, body: Project, who: Principal = guard) -> int:
        return await service.project(pool, who, identifier, body)

    @app.post("/v1/manage/catalog/{digest}/reject")
    async def reject(digest: str, b: Change, who: Principal = guard) -> int:
        return await catalog.reject(pool, who, digest, b)

    @app.put("/v1/manage/budgets/{node}/window")
    async def window(node: UUID, b: Window, who: Principal = guard) -> int:
        return await service.edit(pool, who, node, b)

    @app.put("/v1/manage/budgets/{node}/name")
    async def rename_node(node: UUID, b: Rename, who: Principal = guard) -> int:
        return await service.edit(pool, who, node, b)

    @app.put("/v1/manage/budgets/{node}/failure-policy")
    async def failure_policy(node: UUID, b: NodePolicy, who: Principal = guard) -> int:
        return await service.failure_policy(pool, who, node, b)

    @app.post("/v1/manage/budgets/{node}/archive")
    async def archive(node: UUID, b: Change, who: Principal = guard) -> int:
        return await service.edit(pool, who, node, b)

    @app.post("/v1/manage/reservations/{rid}/recover")
    async def recover(rid: UUID, b: recovery.Recovery, who: Principal = guard) -> str:
        return await recovery.recover(pool, who, rid, b)

    @app.post("/v1/manage/reconciliation/combined", response_model=Reconciliation)
    async def reconcile_accounts(body: Combined, who: Principal = guard) -> Row:
        return await combined(pool, who, body)

    @app.put("/v1/manage/plans/{plan}")
    async def save_plan(plan: UUID, b: Plan, who: Principal = guard) -> int:
        return await service.plan(pool, who, plan, b)

    @app.put("/v1/manage/customers/{customer}")
    async def save_customer(customer: str, b: CustomerChange, who: Principal = guard) -> int:
        return await service.customer(pool, who, customer, b)

    @app.post("/v1/manage/customers/bulk")
    async def bulk_customers(b: BulkCustomers, who: Principal = guard) -> Row:
        return await service.bulk_customers(pool, who, b)

    @app.get("/v1/manage/customers/{customer}")
    async def customer_detail(customer: str, who: Principal = guard) -> Row:
        return await service.customer_detail(pool, who, customer)

    @app.get("/v1/manage/customers/{customer}/usage")
    async def customer_usage(
        customer: str,
        who: Principal = guard,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Row:
        return await service.customer_usage(pool, who, customer, start=start, end=end)

    @app.get("/v1/manage/budgets/{node}/history")
    async def budget_history(node: UUID, who: Principal = guard) -> Row:
        return await service.budget_history(pool, who, node)

    @app.post("/v1/manage/reservations/{rid}/estimates")
    async def record_estimate(rid: UUID, b: Estimate, who: Principal = guard) -> str:
        return await service.record_estimate(pool, who, rid, b)
