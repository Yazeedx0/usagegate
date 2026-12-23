from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from builders import USD, admission
from conftest import Tenant, set_clock

from usagegate_core.admission import Decision
from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key

# Active-window transitions, configuration history and granular management authorization.


PEPPER = b"m" * 32


def admin_headers(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


@pytest.mark.anyio
async def test_active_window_transition_preserves_commitments_and_leases(
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    node = tenant.node(10 * USD, window="lifetime")
    tenant.configure(node, 10 * USD, escrow=(4 * USD, 0, 60))
    leased = AdmissionStore(pool, escrow_holder="worker-a")
    at = datetime(2026, 2, 2, 12, tzinfo=UTC)
    set_clock(tenant.database, at)
    try:
        first = await leased.admit(tenant.org_id, admission(USD))
        assert first.decision is Decision.ADMITTED
        old_chain = tenant.query("""select window_id from budget_counters where node_id=%s""", node)
        assert old_chain == [{"window_id": "lifetime"}]
        old_lease = tenant.leases()[0]
        assert old_lease["state"] == "ACTIVE"
        # Change the active window after counters and a lease already exist.
        pepper = PEPPER
        admin_key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
        app = create_app(store, Authenticator(pool, pepper))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://api",
            headers=admin_headers(admin_key.token),
        ) as client:
            history = await client.get(f"/v1/manage/budgets/{node}/history")
            assert history.status_code == 200
            version = history.json()["versions"][0]["version"]
            assert len(history.json()["versions"]) == 2
            changed = await client.put(
                f"/v1/manage/budgets/{node}/window",
                json={"version": version, "reason": "Switch to weekly", "window": "week"},
            )
            assert changed.status_code == 200
            assert changed.json() == version + 1
            configured = await client.put(
                f"/v1/manage/budgets/{node}",
                json={
                    "version": version + 1,
                    "reason": "Raise ceiling",
                    "limit_nano": 20 * USD,
                    "escrow": {
                        "grant_nano": 4 * USD,
                        "exact_threshold_nano": 0,
                        "idle_seconds": 60,
                    },
                    "suspended": False,
                },
            )
            assert configured.status_code == 200
            versions = (await client.get(f"/v1/manage/budgets/{node}/history")).json()
            assert [row["version"] for row in versions["versions"]] == [4, 3, 2, 1]
            assert versions["versions"][0]["window_kind"] == "week"
            assert versions["versions"][1]["window_revision"] == 1
            assert len(versions["configuration_history"]) == 2
        # A new admission uses a distinct revisioned window counter and its own lease.
        second = await leased.admit(tenant.org_id, admission(USD))
        assert second.decision is Decision.ADMITTED
        counters = tenant.query(
            """select window_id,held_nano,escrow_nano from budget_counters
            where node_id=%s order by window_id""",
            node,
        )
        assert len(counters) == 2
        assert all(":r1" in row["window_id"] or row["window_id"] == "lifetime" for row in counters)
        assert {row["window_id"] for row in counters} == {
            "lifetime",
            counters[1]["window_id"],
        }
        # Keep the new commitment active while the old one expires.
        await leased.extend(tenant.org_id, second.reservation_id, 300)
        # Sweeping the old commitment updates only its historical window counter.
        set_clock(tenant.database, at + timedelta(seconds=61))
        assert await leased.sweep(tenant.org_id, 10) == 1
        old_counter = tenant.query(
            """select held_nano,uncertain_nano from budget_counters
            where node_id=%s and window_id='lifetime'""",
            node,
        )[0]
        assert old_counter == {"held_nano": 3 * USD, "uncertain_nano": USD}
        new_counter = tenant.query(
            """select held_nano,uncertain_nano from budget_counters
            where node_id=%s and window_id<>'lifetime'""",
            node,
        )[0]
        assert new_counter == {"held_nano": 4 * USD, "uncertain_nano": 0}
        assert len(tenant.leases()) == 2
        assert tenant.audit() == []
    finally:
        set_clock(tenant.database, None)


@pytest.mark.anyio
async def test_granular_management_scopes(tenant: Tenant, pool: Any, store: AdmissionStore) -> None:
    node = tenant.node(10 * USD)
    budget_key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.BUDGET_ADMIN}))
    customer_key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.CUSTOMER_ADMIN}))
    app = create_app(store, Authenticator(pool, PEPPER))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api"
    ) as client:
        budget = admin_headers(budget_key.token)
        customer = admin_headers(customer_key.token)
        assert (await client.get("/v1/manage/budgets", headers=budget)).status_code == 200
        assert (
            await client.put(
                f"/v1/manage/budgets/{node}",
                headers=budget,
                json={
                    "version": 1,
                    "reason": "scope test",
                    "limit_nano": 5 * USD,
                    "suspended": False,
                },
            )
        ).status_code == 200
        assert (await client.get("/v1/manage/credentials", headers=budget)).status_code == 403
        assert (
            await client.post(
                "/v1/manage/credentials",
                headers=budget,
                json={"version": 0, "reason": "test", "scopes": ["read"]},
            )
        ).status_code == 403
        assert (
            await client.put(
                "/v1/manage/plans/" + str(uuid4()),
                headers=budget,
                json={"version": 0, "reason": "test", "name": "Pro", "day_limit_nano": USD},
            )
        ).status_code == 403
        plan = uuid4()
        assert (
            await client.put(
                "/v1/manage/plans/" + str(plan),
                headers=customer,
                json={"version": 0, "reason": "test", "name": "Pro", "day_limit_nano": USD},
            )
        ).status_code == 200
        assert (
            await client.put(
                f"/v1/manage/budgets/{node}",
                headers=customer,
                json={
                    "version": 2,
                    "reason": "scope test",
                    "limit_nano": 4 * USD,
                    "suspended": False,
                },
            )
        ).status_code == 403
        # A customer-scoped key can still read customers, but not credentials.
        assert (await client.get("/v1/manage/customers", headers=customer)).status_code == 200
        assert (await client.get("/v1/manage/credentials", headers=customer)).status_code == 403
