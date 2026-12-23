import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from builders import USD
from conftest import Tenant
from offline import CALL_COST, Holder, lease_policy, set_policy
from pg_harness import Database
from test_customers import create_plan, management_client

from usagegate_core.admission import new_reservation_id
from usagegate_core.client_leases import LeaseSecret
from usagegate_core.spool import Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key, revoke_key
from usagegate_server.backend.models import Period
from usagegate_server.db.errors import LeaseCapacityError, LeasePolicyError
from usagegate_server.db.management import browse
from usagegate_server.db.management import tenant as tenant_transaction
from usagegate_server.db.poster import audit, process
from usagegate_server.db.reports import search_requests, totals

# Client leases and failure policies over HTTP: what the SDK and an administrator can do, what
# other credentials cannot, and that no financial view counts a lease and its calls twice.

pytestmark = pytest.mark.anyio
PEPPER = secrets.token_bytes(32)


@pytest.fixture
async def http(store: AdmissionStore, pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(store, Authenticator(pool, PEPPER))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        yield client


async def key(pool: Pool, tenant: Tenant, *scopes: Scope, **kw: Any) -> dict[str, str]:
    issued = await issue_key(pool, PEPPER, tenant.org_id, frozenset(scopes), **kw)
    return {"Authorization": f"Bearer {issued.token}", "X-Key-Id": issued.key_id}


def grant(secret: LeaseSecret, **overrides: Any) -> dict[str, Any]:
    return {
        "lease_id": str(new_reservation_id()),
        "holder_instance_id": "spool-1",
        "verifier": secret.verifier.hex(),
        "tags": {},
        **overrides,
    }


def policy(version: int, name: str, **fields: Any) -> dict[str, Any]:
    return {"version": version, "reason": "Outage plan", "policy": name, **fields}


LEASE = {"amount_nano": USD, "ttl_seconds": 600, "max_percent": 100}


class TestPolicyManagement:
    async def test_an_administrator_sets_each_policy_with_history(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool
    ) -> None:
        node = tenant.node(10 * USD)
        headers = await key(pool, tenant, Scope.BUDGET_ADMIN)
        url = f"/v1/manage/budgets/{node}"
        body = policy(1, "client_lease", lease=LEASE)
        changed = await http.put(f"{url}/failure-policy", json=body, headers=headers)
        assert (changed.status_code, changed.json()) == (200, 2)
        body = policy(2, "fail_open", acknowledge_unbounded_exposure=True)
        assert (await http.put(f"{url}/failure-policy", json=body, headers=headers)).json() == 3
        body = policy(3, "fail_closed")
        assert (await http.put(f"{url}/failure-policy", json=body, headers=headers)).json() == 4
        history = (await http.get(f"{url}/history", headers=headers)).json()
        assert [v["failure_policy"] for v in history["versions"]] == [
            "fail_closed",
            "fail_open",
            "client_lease",
            "fail_closed",
        ]
        assert history["versions"][2]["client_lease_amount_nano"] == USD
        assert [a["version"] for a in history["configuration_history"]] == [4, 3, 2]
        assert {a["actor"] for a in history["configuration_history"]} == {headers["X-Key-Id"]}

    async def test_other_budget_changes_keep_the_policy(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        headers = await key(pool, tenant, Scope.BUDGET_ADMIN)
        url = f"/v1/manage/budgets/{node}"
        base = {"reason": "Change", "version": 2}
        assert (await http.put(f"{url}/name", json={**base, "name": "N"}, headers=headers)).json()
        window = {**base, "version": 3, "window": "week"}
        assert (await http.put(f"{url}/window", json=window, headers=headers)).json() == 4
        limit = {**base, "version": 4, "limit_nano": 5 * USD}
        assert (await http.put(url, json=limit, headers=headers)).json() == 5
        versions = (await http.get(f"{url}/history", headers=headers)).json()["versions"]
        assert {v["failure_policy"] for v in versions[:4]} == {"client_lease"}

    @pytest.mark.parametrize(
        ("body", "status"),
        [
            (policy(1, "fail_open"), 422),  # exposure not acknowledged
            (policy(1, "client_lease"), 422),  # no terms
            (policy(1, "fail_closed", lease=LEASE), 422),
            (policy(1, "client_lease", lease={**LEASE, "ttl_seconds": 5}), 422),
            (policy(1, "client_lease", lease={**LEASE, "max_percent": 101}), 422),
            (policy(1, "client_lease", lease={**LEASE, "amount_nano": 0}), 422),
            (policy(1, "sometimes"), 422),
            (policy(7, "fail_closed"), 409),
        ],
    )
    async def test_invalid_and_stale_changes_are_refused(
        self,
        http: httpx.AsyncClient,
        tenant: Tenant,
        pool: Pool,
        body: dict[str, Any],
        status: int,
    ) -> None:
        node = tenant.node(USD)
        headers = await key(pool, tenant, Scope.BUDGET_ADMIN)
        url = f"/v1/manage/budgets/{node}/failure-policy"
        response = await http.put(url, json=body, headers=headers)
        assert response.status_code == status, response.text
        [row] = tenant.query("SELECT version FROM budget_nodes WHERE node_id=%s", node)
        assert row["version"] == 1

    async def test_fail_open_is_refused_below_a_stricter_budget_with_the_reason(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(10 * USD)
        child = tenant.node(USD, parent=root)
        headers = await key(pool, tenant, Scope.BUDGET_ADMIN)
        body = policy(1, "fail_open", acknowledge_unbounded_exposure=True)
        url = f"/v1/manage/budgets/{child}/failure-policy"
        response = await http.put(url, json=body, headers=headers)
        assert response.status_code == 422
        assert "fail_open" in response.json()["detail"]

    async def test_scope_subtree_and_tenant_limit_who_can_change_it(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD)
        inside, outside = tenant.node(USD, parent=root), tenant.node(USD)
        other = Tenant(database)
        body = policy(1, "client_lease", lease=LEASE)

        async def attempt(node: uuid.UUID, headers: dict[str, str]) -> int:
            url = f"/v1/manage/budgets/{node}/failure-policy"
            return (await http.put(url, json=body, headers=headers)).status_code

        assert await attempt(inside, await key(pool, tenant, Scope.ADMIT, Scope.READ)) == 403
        assert await attempt(inside, await key(pool, other, Scope.ADMIN)) == 409  # not found there
        scoped = await key(pool, tenant, Scope.BUDGET_ADMIN, subtree=root)
        assert await attempt(outside, scoped) == 403
        assert await attempt(inside, scoped) == 200
        assert (await http.put(f"/v1/manage/budgets/{inside}/failure-policy")).status_code == 401


class TestLeaseRoutes:
    async def test_policy_grant_replay_and_renewal(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool
    ) -> None:
        node = tenant.node(10 * USD, selector={"project": "p"})
        lease_policy(tenant, node, USD)
        headers = await key(pool, tenant, Scope.ADMIT)
        tags = {"project": "p", "feature": "ignored"}
        learned = await http.post("/v1/failure-policy", json={"tags": tags}, headers=headers)
        answer = learned.json()
        assert answer.pop("prices").startswith("0.0-")
        assert answer == {
            "policy": "client_lease",
            "strict": False,
            "suspended": False,
            "lease_amount_nano": USD,
            "lease_ttl_seconds": 600,
            "selector_keys": ["project"],
        }
        secret = LeaseSecret.new()
        body = grant(secret, tags=tags)
        first = await http.post("/v1/client-leases", json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert (first.json()["amount_nano"], first.json()["replay"]) == (USD, False)
        assert 0 < first.json()["lifetime_ms"] <= 600_000
        again = await http.post("/v1/client-leases", json=body, headers=headers)
        assert again.json()["replay"] is True
        assert tenant.counter(node)["held_nano"] == USD
        conflict = await http.post(
            "/v1/client-leases", json={**body, "holder_instance_id": "spool-2"}, headers=headers
        )
        assert conflict.status_code == 409
        renew = f"/v1/client-leases/{body['lease_id']}/renew"
        proof = {"holder_instance_id": "spool-1", "secret": secret.value.hex()}
        assert (await http.post(renew, json=proof, headers=headers)).status_code == 200
        stolen = {**proof, "holder_instance_id": "spool-2"}
        assert (await http.post(renew, json=stolen, headers=headers)).status_code in {404, 409}
        guessed = {**proof, "secret": secrets.token_hex(32)}
        refused = await http.post(renew, json=guessed, headers=headers)
        assert refused.status_code in {404, 409}
        assert guessed["secret"] not in refused.text
        assert tenant.counter(node)["held_nano"] == USD

    async def test_refusals_carry_stable_codes(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool
    ) -> None:
        node = tenant.node(USD)
        headers = await key(pool, tenant, Scope.ADMIT)

        async def attempt() -> tuple[int, str]:
            response = await http.post(
                "/v1/client-leases", json=grant(LeaseSecret.new()), headers=headers
            )
            return response.status_code, response.json()["error"]["code"]

        assert (await attempt())[1] == "lease_policy"
        lease_policy(tenant, node, 2 * USD)
        assert (await attempt())[1] == "lease_capacity"
        malformed = grant(LeaseSecret.new(), verifier="00")
        response = await http.post("/v1/client-leases", json=malformed, headers=headers)
        assert response.status_code == 422

    async def test_credentials_limit_leases_like_admissions(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD)
        node = tenant.node(10 * USD, parent=root, selector={"project": "a"})
        other_node = tenant.node(10 * USD, parent=root, selector={"project": "b"})
        for target in (root, node, other_node):
            lease_policy(tenant, target, USD)
        reader = await key(pool, tenant, Scope.READ, Scope.INGEST)
        scoped = await key(pool, tenant, Scope.ADMIT, subtree=node)
        stranger = await key(pool, Tenant(database), Scope.ADMIT)
        secret = LeaseSecret.new()
        body = grant(secret, tags={"project": "a"})
        proof = {"holder_instance_id": "spool-1", "secret": secret.value.hex()}
        renew = f"/v1/client-leases/{body['lease_id']}/renew"
        for url, payload in (
            ("/v1/failure-policy", {"tags": {"project": "a"}}),
            ("/v1/client-leases", body),
            (renew, proof),
        ):
            assert (await http.post(url, json=payload)).status_code == 401
            assert (await http.post(url, json=payload, headers=reader)).status_code == 403
        assert (await http.post("/v1/client-leases", json=body, headers=scoped)).is_success
        assert (await http.post(renew, json=proof, headers=scoped)).is_success
        outside = grant(LeaseSecret.new(), tags={"project": "b"})
        refused = await http.post("/v1/client-leases", json=outside, headers=scoped)
        assert refused.status_code == 403, refused.text
        crossed = await http.post(renew, json=proof, headers=stranger)
        assert crossed.status_code == 404, crossed.text
        elsewhere = await key(pool, tenant, Scope.ADMIT, subtree=other_node)
        assert (await http.post(renew, json=proof, headers=elsewhere)).status_code in {403, 404}

    async def test_a_revoked_key_can_neither_renew_nor_grant(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool, store: AdmissionStore
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        headers = await key(pool, tenant, Scope.ADMIT)
        secret = LeaseSecret.new()
        body = grant(secret)
        assert (await http.post("/v1/client-leases", json=body, headers=headers)).is_success
        await revoke_key(pool, tenant.org_id, headers["X-Key-Id"])
        auth = Authenticator(pool, PEPPER)  # another replica, or this one after its notification
        transport = httpx.ASGITransport(app=create_app(store, auth))
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as replica:
            proof = {"holder_instance_id": "spool-1", "secret": secret.value.hex()}
            url = f"/v1/client-leases/{body['lease_id']}/renew"
            assert (await replica.post(url, json=proof, headers=headers)).status_code == 401
            more = grant(LeaseSecret.new())
            response = await replica.post("/v1/client-leases", json=more, headers=headers)
            assert response.status_code == 401
        # The capacity it already reserved stays counted: that is the holder's whole exposure.
        assert tenant.counter(node)["held_nano"] == USD


class TestCustomerPlans:
    async def test_a_leased_customer_keeps_its_limits_through_a_plan_change(
        self, tenant: Tenant, pool: Pool, store: AdmissionStore, tmp_path: Path
    ) -> None:
        project = tenant.node(50 * USD, selector={"project": "app"})
        lease_policy(tenant, project, 2 * USD)
        small, large = uuid.uuid4(), uuid.uuid4()
        admin, client = await management_client(tenant, pool, store)
        async with client:
            rule = {
                "policy": "client_lease",
                "lease": {"amount_nano": 2 * USD, "ttl_seconds": 600, "max_percent": 100},
            }
            await create_plan(
                admin,
                small,
                parent=project,
                day=4 * USD,
                week=20 * USD,
                month=40 * USD,
                failure=rule,
            )
            await create_plan(
                admin,
                large,
                parent=project,
                day=20 * USD,
                week=40 * USD,
                month=40 * USD,
                failure=rule,
            )
            customer = {"version": 0, "reason": "Signup", "plan": str(small)}
            await admin.put_customer("alice", customer)
            tags = {"project": "app", "customer": "alice"}
            holder = Holder.new(tenant, store, tmp_path, tags=tags, at=datetime.now(UTC))
            lease = await holder.grant()
            calls = [holder.debit(lease, USD)]
            await holder.grant()  # 4 of 4 USD for the day
            with pytest.raises(LeaseCapacityError):
                await holder.grant()
            await admin.put_customer("alice", {**customer, "version": 1, "plan": str(large)})
            upgraded = await holder.grant()  # the larger limit applies to new capacity at once
            calls.append(holder.debit(lease, USD))
            await admin.put_customer("alice", {**customer, "version": 2, "suspended": True})
            for held in (lease, upgraded):
                with pytest.raises(LeasePolicyError):
                    await holder.renew(held.lease_id)
        for lease_id in list(holder.secrets):
            holder.spool.return_lease(lease_id)
        for rid in calls:
            holder.settle(rid)
        await holder.ship()
        await _posted(pool, tenant)
        rows = tenant.query("SELECT held_nano,uncertain_nano,spent_nano FROM budget_counters")
        assert len(rows) == 4  # project and the customer's day, week and month
        assert {tuple(row.values()) for row in rows} == {(0, 0, 2 * CALL_COST)}
        assert await audit(pool, tenant.org_id) == []

    async def test_a_plan_decides_the_policy_of_its_customers(
        self, tenant: Tenant, pool: Pool, store: AdmissionStore
    ) -> None:
        project = tenant.node(50 * USD, selector={"project": "app"})
        set_policy(tenant, project, "fail_open", acknowledged=True)
        plan = uuid.uuid4()
        tags = {"project": "app", "customer": "alice"}
        admin, client = await management_client(tenant, pool, store)
        async with client:
            rule = {"policy": "fail_open", "acknowledge_unbounded_exposure": True}
            await create_plan(admin, plan, parent=project, failure=rule)
            await admin.put_customer("alice", {"version": 0, "reason": "New", "plan": str(plan)})

            async def effective() -> str:
                return (await store.failure_policy(tenant.org_id, tags)).policy

            assert await effective() == "fail_open"
            await create_plan(admin, plan, parent=project, version=1, name="Renamed")
            assert await effective() == "fail_open"  # omitted: unchanged
            await create_plan(admin, plan, parent=project, version=2, strict=True)
            assert await effective() == "fail_closed"  # strict is never weakened
            await create_plan(admin, plan, parent=project, version=3, failure=rule)
            set_policy(tenant, project, "fail_closed")
            await admin.put_customer("bob", {"version": 0, "reason": "New", "plan": str(plan)})
            tags["customer"] = "bob"
            assert await effective() == "fail_closed"  # and the customer is still created


async def _posted(pool: Pool, tenant: Tenant) -> None:
    while await process(pool, tenant.org_id):
        pass


def _period(**fields: Any) -> Period:
    now = datetime.now(UTC)
    return Period(start=now - timedelta(days=1), end=now + timedelta(days=1), **fields)


class TestViews:
    @pytest.mark.invariant("LS1")
    async def test_a_lease_and_its_calls_are_counted_once(
        self,
        tenant: Tenant,
        pool: Pool,
        store: AdmissionStore,
        tmp_path: Path,
    ) -> None:
        node = tenant.node(10 * USD, selector={"customer": "c"})
        lease_policy(tenant, node, USD)
        holder = Holder.new(tenant, store, tmp_path, tags={"customer": "c"})
        lease = await holder.grant()
        settled = holder.debit(lease, 2 * CALL_COST)
        open_call = holder.debit(lease, 5 * CALL_COST)
        holder.settle(settled)
        await holder.ship()
        await _posted(pool, tenant)
        rest = USD - 7 * CALL_COST
        counter = tenant.counter(node)
        assert (counter["spent_nano"], counter["held_nano"]) == (
            CALL_COST,
            rest + 5 * CALL_COST,
        )
        async with tenant_transaction(pool, tenant.org_id) as conn:
            summary = await totals(conn, _period(node=node))
            listed, _, _ = await search_requests(
                conn,
                subtree=None,
                q="",
                start=None,
                end=None,
                states=[],
                provider=None,
                model=None,
                node=None,
                project=None,
                customer=None,
                agent=None,
                feature=None,
                credential=None,
                order="desc",
                limit=50,
                offset=0,
            )
            health = (await browse(conn, "health"))[0]
            leases = await browse(conn, "client-leases")
            raw = await browse(conn, "requests")
            holds = await browse(conn, "holds")
        assert (summary["requests"], summary["accepted"], summary["holds"]) == (2, 2, 1)
        assert summary["confirmed_nano"] == str(CALL_COST)
        ids = {str(settled), str(open_call)}
        assert {row["reservation_id"] for row in listed} == ids
        assert {row["reservation_id"] for row in raw} == ids
        # Holds are capacity: the lease's rest plus the open call is exactly the held counter.
        assert sum(row["hold_nano"] for row in holds) == counter["held_nano"]
        assert health["active_reservations"] == 1
        assert health["active_client_leases"] == 1
        assert health["client_lease_nano"] == rest
        assert health["client_lease_stranded_nano"] == 0
        assert health["unenforced_calls_last_hour"] == 0
        assert [
            (row["state"], row["amount_nano"], row["debited_nano"], row["outstanding_nano"])
            for row in leases
        ] == [("HELD", USD, 7 * CALL_COST, rest)]

    async def test_reclaimed_leases_and_unenforced_calls_are_visible(
        self, tenant: Tenant, pool: Pool, store: AdmissionStore, tmp_path: Path
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        holder = Holder.new(tenant, store, tmp_path)
        lease = await holder.grant()
        with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "UPDATE usagegate.reservations SET deadline=now()-interval '1 day' "
                "WHERE reservation_id=%s",
                (lease.lease_id,),
            )
        await _posted(pool, tenant)
        set_policy(tenant, node, "fail_open", acknowledged=True)
        holder.unenforced(CALL_COST, new_reservation_id())
        await holder.ship()
        await _posted(pool, tenant)
        async with tenant_transaction(pool, tenant.org_id) as c:
            health = (await browse(c, "health"))[0]
            listed = (await browse(c, "client-leases"))[0]
        assert (health["active_client_leases"], health["client_lease_stranded_nano"]) == (0, USD)
        assert health["unenforced_calls_last_hour"] == 1
        assert (listed["state"], listed["stranded_nano"]) == ("UNCERTAIN", USD)

    async def test_listing_needs_budget_administration_and_hides_the_verifier(
        self, http: httpx.AsyncClient, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        admitter = await key(pool, tenant, Scope.ADMIT)
        secret = LeaseSecret.new()
        body = grant(secret)
        assert (await http.post("/v1/client-leases", json=body, headers=admitter)).is_success
        url = "/v1/manage/client-leases"
        assert (await http.get(url, headers=admitter)).status_code == 403
        listed = await http.get(url, headers=await key(pool, tenant, Scope.BUDGET_ADMIN))
        assert [row["lease_id"] for row in listed.json()] == [body["lease_id"]]
        assert secret.verifier.hex() not in listed.text
        assert "verifier" not in listed.text
        other = await key(pool, Tenant(database), Scope.ADMIN)
        assert (await http.get(url, headers=other)).json() == []
        scoped = await key(pool, tenant, Scope.ADMIN, subtree=node)
        assert (await http.get(url, headers=scoped)).status_code == 403


class TestReturnOverHttp:
    @pytest.mark.invariant("LS3")
    async def test_the_return_fact_releases_only_the_undebited_rest(
        self,
        http: httpx.AsyncClient,
        tenant: Tenant,
        pool: Pool,
        store: AdmissionStore,
        tmp_path: Path,
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        holder = Holder.new(tenant, store, tmp_path)
        lease = await holder.grant()
        call = holder.debit(lease, 4 * CALL_COST)
        holder.spool.return_lease(lease.lease_id)
        end, body = holder.spool.batch()
        ingest = await key(pool, tenant, Scope.INGEST)
        no_ingest = await key(pool, tenant, Scope.ADMIT)
        assert (await http.post("/v1/ingest", content=body, headers=no_ingest)).status_code == 403
        for _ in range(2):  # a lost acknowledgment is retried without a second effect
            assert (await http.post("/v1/ingest", content=body, headers=ingest)).is_success
        holder.spool.acknowledge(end)
        await _posted(pool, tenant)
        assert tenant.counter(node)["held_nano"] == 4 * CALL_COST
        holder.settle(call)
        _, body = holder.spool.batch()
        assert (await http.post("/v1/ingest", content=body, headers=ingest)).is_success
        await _posted(pool, tenant)
        counter = tenant.counter(node)
        assert (counter["held_nano"], counter["spent_nano"]) == (0, CALL_COST)

    @pytest.mark.invariant("S6")
    async def test_a_copied_spool_is_counted_in_full_and_reported(
        self, tenant: Tenant, pool: Pool, store: AdmissionStore, tmp_path: Path
    ) -> None:
        """A VM snapshot of a running holder: both copies keep its identity and its lease."""
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        holder = Holder.new(tenant, store, tmp_path / "a")
        lease = await holder.grant()
        holder.debit(lease, USD // 4)
        copy = tmp_path / "b" / holder.spool.path.name
        copy.parent.mkdir()
        holder.spool.db.execute(f"VACUUM INTO '{copy}'")
        clone = Holder(tenant, store, continue_copy(copy))
        assert clone.spool.instance == holder.spool.instance
        for _ in range(3):  # 3/4 more each: together 7/4 of the lease
            first, second = holder.debit(lease, USD // 4), clone.debit(lease, USD // 4)
            holder.settle(first)
            clone.settle(second)
            await holder.ship()
            await clone.ship()
        await _posted(pool, tenant)
        kinds = {row["kind"] for row in tenant.query("SELECT kind FROM alert_outbox")}
        assert {"spool_copied", "lease_duplicate_consumption"} <= kinds
        counter = tenant.counter(node)
        assert counter["spent_nano"] == 6 * CALL_COST  # every call of both copies is in the ledger
        assert counter["held_nano"] == USD // 4  # the shared first call, still open
        # A copy cannot give capacity back: it cannot know what the other one dispatched.
        rid = new_reservation_id()
        clone.spool.track(rid)
        clone.spool.return_lease(lease.lease_id)
        await clone.ship()
        await _posted(pool, tenant)
        assert await audit(pool, tenant.org_id) == []


class _Copy(Spool):
    def _recover(self, high: int) -> None:
        """A snapshot resumes the process too: there is no crash to recover from."""


def continue_copy(path: Path) -> Spool:
    spool = _Copy(path, adopt=True)
    spool.adopted = False
    return spool
