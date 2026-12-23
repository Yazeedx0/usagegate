import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from builders import USD, admission, with_retries
from conftest import Tenant, set_clock

import usagegate
from usagegate_core.admission import (
    AdmissionError,
    AdmissionRequest,
    AdmissionResult,
    Decision,
)
from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.db.errors import NoBudgetNodeError
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.management.models import BulkCustomers, Plan

# Per-customer budget plans, materialization, concurrency, transitions and bulk identity.


PEPPER = b"c" * 32


async def management_client(
    tenant: Tenant, pool: Any, store: Any, *scopes: Scope
) -> tuple[usagegate.AsyncManagementClient, httpx.AsyncClient]:
    issued = await issue_key(pool, PEPPER, tenant.org_id, frozenset(scopes or (Scope.ADMIN,)))
    app = create_app(store, Authenticator(pool, PEPPER))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api")
    admin = usagegate.AsyncManagementClient("https://api", issued.token, http=http)
    return admin, http


async def create_plan(
    admin: usagegate.AsyncManagementClient,
    plan: Any,
    *,
    parent: Any = None,
    day: int = 2 * USD,
    week: int = 5 * USD,
    month: int = 10 * USD,
    version: int = 0,
    name: str = "Pro",
    **extra: Any,
) -> int:
    return await admin.put_plan(
        plan,
        {
            "version": version,
            "reason": "Plan template",
            "name": name,
            "timezone": "UTC",
            "day_limit_nano": day,
            "week_limit_nano": week,
            "month_limit_nano": month,
            "parent": str(parent) if parent else None,
            **extra,
        },
    )


@pytest.mark.anyio
async def test_customer_plan_enforcement_and_lifecycle(  # noqa: PLR0915
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    root = tenant.node(100 * USD)
    project = tenant.node(50 * USD, parent=root, selector={"project": "app"})
    plan = uuid4()
    other_plan = uuid4()
    admin, http = await management_client(tenant, pool, store)
    try:
        assert await create_plan(admin, plan, parent=project) == 1
        assert (
            await create_plan(
                admin, other_plan, parent=project, day=3 * USD, week=8 * USD, month=20 * USD
            )
            == 1
        )
        bulk = await admin.bulk_customers(
            {
                "version": 0,
                "reason": "Import customers",
                "plan": str(plan),
                "timezone": "UTC",
                "external_ids": ["alice", "bob"],
            }
        )
        assert bulk == {"created": 2, "updated": 0, "total": 2}
        # Only the shared nodes exist before first use: no per-customer manual nodes.
        assert tenant.query("select count(*) n from budget_nodes where selector ? 'customer'") == [
            {"n": 0}
        ]
        base = datetime(2026, 1, 5, 12, tzinfo=UTC)  # Monday
        set_clock(tenant.database, base)
        try:
            tags = {"project": "app"}
            first = await store.admit(tenant.org_id, admission(USD, tags=tags, customer="alice"))
            assert first.decision is Decision.ADMITTED
            assert tenant.query(
                """select selector->>'customer' customer,window_kind
                from budget_nodes where selector ? 'customer' order by window_kind"""
            ) == [
                {"customer": "alice", "window_kind": "day"},
                {"customer": "alice", "window_kind": "month"},
                {"customer": "alice", "window_kind": "week"},
            ]
            # Independent customers sharing the project.
            assert (
                await store.admit(tenant.org_id, admission(USD, tags=tags, customer="bob"))
            ).decision is Decision.ADMITTED
            # Alice day limit 2 USD: another 1 admitted, next denied on the day node.
            assert (
                await store.admit(tenant.org_id, admission(USD, tags=tags, customer="alice"))
            ).decision is Decision.ADMITTED
            denied = await store.admit(tenant.org_id, admission(USD, tags=tags, customer="alice"))
            assert denied.decision is Decision.DENIED
            assert denied.denied_reason == "insufficient_capacity"
            # Bob is unaffected by Alice's exhaustion.
            assert (
                await store.admit(tenant.org_id, admission(USD, tags=tags, customer="bob"))
            ).decision is Decision.ADMITTED
            # Project limit shared across customers is reduced by both.
            project_counter = tenant.query(
                """select held_nano from budget_counters where node_id=%s""", project
            )[0]
            assert project_counter["held_nano"] == 4 * USD
            # Next day rolls the daily counter; weekly/monthly consumption stays.
            set_clock(tenant.database, base + timedelta(days=1))
            assert (
                await store.admit(tenant.org_id, admission(USD, tags=tags, customer="alice"))
            ).decision is Decision.ADMITTED
            # Override Alice's month and day; consumed counters are preserved.
            detail = await admin.customer("alice")
            alice_version = detail["customer"]["version"]
            node_ids = sorted(n["node_id"] for n in detail["nodes"])
            await admin.put_customer(
                "alice",
                {
                    "version": alice_version,
                    "reason": "Individual override",
                    "plan": str(plan),
                    "timezone": "UTC",
                    "overrides": {"day": 4 * USD},
                    "suspended": False,
                },
            )
            detail = await admin.customer("alice")
            assert sorted(n["node_id"] for n in detail["nodes"]) == node_ids
            # Suspension denies new admissions without discarding consumption.
            await admin.put_customer(
                "alice",
                {
                    "version": alice_version + 1,
                    "reason": "Suspend",
                    "plan": str(plan),
                    "timezone": "UTC",
                    "overrides": {"day": 4 * USD},
                    "suspended": True,
                },
            )
            suspended = await store.admit(
                tenant.org_id, admission(USD, tags=tags, customer="alice")
            )
            assert (suspended.decision, suspended.denied_reason) == (Decision.DENIED, "suspended")
            await admin.put_customer(
                "alice",
                {
                    "version": alice_version + 2,
                    "reason": "Reactivate",
                    "plan": str(plan),
                    "timezone": "UTC",
                    "overrides": {"day": 4 * USD},
                    "suspended": False,
                },
            )
            assert (
                await store.admit(tenant.org_id, admission(USD, tags=tags, customer="alice"))
            ).decision is Decision.ADMITTED
            # Plan transition updates limits in place and preserves consumption.
            before = tenant.query(
                """select node_id,spent_nano,held_nano,uncertain_nano from budget_counters
                where node_id=any(%s::uuid[]) order by node_id,window_id""",
                node_ids,
            )
            await admin.put_customer(
                "alice",
                {
                    "version": alice_version + 3,
                    "reason": "Upgrade plan",
                    "plan": str(other_plan),
                    "timezone": "UTC",
                    "overrides": {},
                    "suspended": False,
                },
            )
            after = tenant.query(
                """select node_id,spent_nano,held_nano,uncertain_nano from budget_counters
                where node_id=any(%s::uuid[]) order by node_id,window_id""",
                node_ids,
            )
            assert after == before
            assert {n["limit_nano"] for n in (await admin.customer("alice"))["nodes"]} == {
                3 * USD,
                8 * USD,
                20 * USD,
            }
            # Same customer across providers shares the same customer counters.
            await store.admit(
                tenant.org_id,
                admission(
                    USD,
                    provider="anthropic",
                    api="messages",
                    model="claude-3-haiku",
                    tags=tags,
                    customer="alice",
                ),
            )
            usage = await admin.customer_usage("alice")
            assert {(p["provider"], p["model"]) for p in usage["points"]} >= {
                ("openai", "gpt-5"),
                ("anthropic", "claude-3-haiku"),
            }
            listing = await admin._call("GET", "/v1/manage/customers", params={"q": "alice"})
            assert {row["external_id"] for row in listing} == {"alice"}
            # Identity is validated from trusted context; arbitrary or missing tags fail closed.
            with pytest.raises(NoBudgetNodeError):
                await store.admit(tenant.org_id, admission(USD, tags=tags))
            with pytest.raises(NoBudgetNodeError):
                await store.admit(tenant.org_id, admission(USD, tags=tags, customer="invented"))
            with pytest.raises(AdmissionError):
                admission(USD, tags={"customer": "bob"}, customer="alice")
            assert tenant.audit() == []
        finally:
            set_clock(tenant.database, None)
    finally:
        await admin.aclose()
        await http.aclose()


@pytest.mark.anyio
async def test_template_selector_cannot_be_bypassed_by_missing_tag(
    tenant: Tenant, store: AdmissionStore
) -> None:
    root = tenant.node(10 * USD)
    tenant.node(USD, parent=root, selector={"user": "*"})
    assert (
        await store.admit(tenant.org_id, admission(USD, tags={"user": "u1"}))
    ).decision is Decision.ADMITTED
    with pytest.raises(NoBudgetNodeError):
        await store.admit(tenant.org_id, admission(USD))


@pytest.mark.anyio
async def test_concurrent_customer_materialization_and_worker_enforcement(
    tenant: Tenant, database: Any, store: AdmissionStore
) -> None:
    root = tenant.node(1000 * USD)
    plan = uuid4()
    admin, http = await management_client(tenant, store.pool, store)
    second_pool = create_pool(
        PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=20, acquire_timeout_s=60)
    )
    await second_pool.open(wait=True)
    try:
        await create_plan(admin, plan, parent=root, day=5 * USD, week=50 * USD, month=500 * USD)
        await admin.bulk_customers(
            {
                "version": 0,
                "reason": "Import",
                "plan": str(plan),
                "timezone": "UTC",
                "external_ids": ["same", "other-a", "other-b"],
            }
        )
        # Two independent stores/pools represent separate API workers/replicas.
        worker = AdmissionStore(second_pool, escrow_holder="replica-2")

        async def admit(i: int, request: AdmissionRequest) -> AdmissionResult:
            replica = store if i % 2 == 0 else worker
            return await with_retries(lambda: replica.admit(tenant.org_id, request), Counter())

        first_use = await asyncio.gather(
            *(admit(i, admission(USD, tags={"project": "p"}, customer="same")) for i in range(20))
        )
        assert sum(r.decision is Decision.ADMITTED for r in first_use) == 5
        assert sum(r.decision is Decision.DENIED for r in first_use) == 15
        assert tenant.query(
            """select count(*) nodes from budget_nodes where selector->>'customer'='same'"""
        ) == [{"nodes": 3}]
        assert tenant.query(
            """select sum(held_nano)::bigint held from budget_counters
            where node_id in (select node_id from budget_nodes
              where selector->>'customer'='same' and window_kind='day')"""
        ) == [{"held": 5 * USD}]
        # Day limit 5 USD reached exactly; concurrent extra admissions deny without overshoot.
        overflow = await asyncio.gather(
            *(admit(i, admission(USD, tags={"project": "p"}, customer="same")) for i in range(10))
        )
        assert all(r.decision is Decision.DENIED for r in overflow)
        assert tenant.query(
            """select held_nano from budget_counters where node_id in
            (select node_id from budget_nodes where selector->>'customer'='same'
             and window_kind='day')"""
        ) == [{"held_nano": 5 * USD}]
        # Independent customers sharing the parent remain independent.
        independent = await asyncio.gather(
            *(
                store.admit(
                    tenant.org_id,
                    admission(USD, tags={"project": "p"}, customer=customer),
                )
                for customer in ("other-a", "other-b")
            )
        )
        assert all(r.decision is Decision.ADMITTED for r in independent)
        assert tenant.audit() == []
    finally:
        await second_pool.close()
        await admin.aclose()
        await http.aclose()


@pytest.mark.anyio
async def test_bulk_hundred_thousand_identities(
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    plan = uuid4()
    admin, http = await management_client(tenant, pool, store)
    try:
        await create_plan(admin, plan, day=USD, week=USD, month=USD)
        identifiers = [f"c{i:06d}" for i in range(100_000)]
        result = await admin.bulk_customers(
            {
                "version": 0,
                "reason": "Bulk customer import",
                "plan": str(plan),
                "timezone": "UTC",
                "external_ids": identifiers,
            }
        )
        assert result["created"] == 100_000
        assert tenant.query("select count(*) n from customers") == [{"n": 100_000}]
        assert tenant.query("select count(*) n from budget_nodes where selector ? 'customer'") == [
            {"n": 0}
        ]
        # One first-use admission lazily materializes only the caller's plan nodes.
        assert (
            await store.admit(tenant.org_id, admission(USD, customer="c000001"))
        ).decision is Decision.ADMITTED
        assert tenant.query("select count(*) n from budget_nodes where selector ? 'customer'") == [
            {"n": 3}
        ]
    finally:
        await admin.aclose()
        await http.aclose()


def test_customer_plan_models_validate() -> None:
    with pytest.raises(ValueError, match="At least one window"):
        Plan(version=0, reason="x", name="Empty")
    with pytest.raises(ValueError, match="Duplicate"):
        BulkCustomers(
            version=0,
            reason="x",
            plan=uuid4(),
            timezone="UTC",
            external_ids=["a", "a"],
        )
