import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from builders import USD, admission, settlement_facts
from conftest import Tenant, set_clock
from synthetic_contract import install_contract

from usagegate_core.admission import new_reservation_id
from usagegate_core.events import AttemptOutcome, Fact, FactKind, UsageFact
from usagegate_core.usage import UsageStatus
from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Principal, Scope, issue_key
from usagegate_server.billing.evidence import Invoice
from usagegate_server.billing.service import reconcile
from usagegate_server.billing.sources import Line
from usagegate_server.db.management import ManagementError
from usagegate_server.db.poster import process
from usagegate_server.ingest import ingest
from usagegate_server.management.models import Account
from usagegate_server.management.recovery import Recovery, recover
from usagegate_server.management.service import settings

# E2 evidence isolation, late E1 evidence, corrections and coordinated reconciliation recovery.


PEPPER = b"z" * 32


def e2_facts(rid: Any, at: datetime) -> tuple[Fact, ...]:
    intent = Fact(
        event_id=new_reservation_id(),
        instance_id=rid.hex,
        local_seq=1,
        sequence=1,
        reservation_id=rid,
        occurred_at=at,
        kind=FactKind.ATTEMPT_INTENT,
        attempt_no=1,
        intent_id=new_reservation_id(),
    )
    usage = UsageFact(
        provider="google",
        api="generate_content",
        model_requested="gemini-2.5-flash",
        model="gemini-2.5-flash",
        status=UsageStatus.MISSING,
        confirmed=(),
        lower_bounds=(),
        estimated=(("input.text", 1000), ("output.text", 500)),
        occurred_at=at,
        source="client-estimate",
    )
    finish = replace(
        intent,
        event_id=new_reservation_id(),
        sequence=2,
        local_seq=2,
        kind=FactKind.ATTEMPT_FINISHED,
        outcome=AttemptOutcome.UNCERTAIN,
        usage=usage,
    )
    close = replace(
        intent,
        event_id=new_reservation_id(),
        sequence=3,
        local_seq=3,
        kind=FactKind.RESERVATION_SETTLED,
        attempt_no=None,
        intent_id=None,
        attempts=1,
        tags=(),
    )
    return intent, finish, close


@pytest.mark.anyio
async def test_e2_client_estimate_never_becomes_confirmed_charge(
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    tenant.node(10 * USD)
    at = datetime(2025, 3, 1, tzinfo=UTC)
    set_clock(tenant.database, at)
    try:
        rid = (
            await store.admit(
                tenant.org_id,
                admission(
                    500000,
                    provider="google",
                    model="gemini-2.5-flash",
                    api="generate_content",
                ),
            )
        ).reservation_id
        facts = e2_facts(rid, at)
        ingest_principal = Principal(tenant.org_id, "test", frozenset({Scope.INGEST}), None)
        # First load a priced E1 fact to make the provider route unambiguous, then E2 only.
        await ingest(
            store.pool,
            ingest_principal,
            json.dumps([x.to_json_dict() for x in facts]).encode(),
        )
        await process(store.pool, tenant.org_id)
        row = tenant.query("select state,charged_nano,uncertain_nano from reservations")[0]
        assert row["state"] == "UNCERTAIN"
        assert row["charged_nano"] == 0
        assert row["uncertain_nano"] == 500000
        assert tenant.query("select usage->'estimated' estimated from attempts")[0][
            "estimated"
        ] == {"input.text": 1000, "output.text": 500}
        assert tenant.query("select * from journal") == []
        # Record structured E2 evidence through the management API.
        key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIN}))
        app = create_app(store, Authenticator(pool, PEPPER))
        evidence_id = uuid4()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://api",
            headers={"Authorization": "Bearer " + key.token},
        ) as client:
            response = await client.post(
                f"/v1/manage/reservations/{rid}/estimates",
                json={
                    "version": 0,
                    "reason": "Client-side estimate evidence",
                    "evidence_id": str(evidence_id),
                    "amount_nano": 1234,
                    "usage": {"input.text": 1000, "output.text": 500},
                    "source": "sdk-estimate",
                },
            )
            assert response.status_code == 200
            assert response.json() == str(evidence_id)
            replay = await client.post(
                f"/v1/manage/reservations/{rid}/estimates",
                json={
                    "version": 0,
                    "reason": "Client-side estimate evidence",
                    "evidence_id": str(evidence_id),
                    "amount_nano": 1234,
                    "usage": {"input.text": 1000, "output.text": 500},
                    "source": "sdk-estimate",
                },
            )
            assert replay.status_code == 200
            assert (await client.get("/v1/manage/estimates")).json()[0]["amount_nano"] == 1234
            # E2 alone leaves state, ledger and counters untouched.
            assert (
                tenant.query("select state,charged_nano,uncertain_nano from reservations")[0] == row
            )
        assert tenant.audit() == []
    finally:
        set_clock(tenant.database, None)


@pytest.mark.anyio
async def test_late_evidence_and_corrected_invoices_after_reconciliation(
    tenant: Tenant, store: AdmissionStore
) -> None:
    at = datetime(2025, 4, 1, tzinfo=UTC)
    tenant.node(10**10)
    set_clock(tenant.database, at)
    try:
        pepper = b"r" * 32
        key = await issue_key(store.pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
        admin = await Authenticator(store.pool, pepper).authenticate(key.token, Scope.ADMIN)
        account = uuid4()
        await settings(
            pool=store.pool,
            who=admin,
            target=account,
            b=Account(
                provider="google",
                external_id="corrected",
                delay_hours=24,
                version=0,
                reason="fixture",
            ),
        )
        # An unpriced reservation arrives before pricing is available.
        rid = (
            await store.admit(
                tenant.org_id,
                admission(
                    500000,
                    provider="google",
                    model="gemini-2.5-flash",
                    api="generate_content",
                ),
            )
        ).reservation_id
        facts = settlement_facts(rid, at=at, instance=rid.hex)
        ingest_principal = Principal(tenant.org_id, "test", frozenset({Scope.INGEST}), None)
        await ingest(
            store.pool,
            ingest_principal,
            json.dumps([x.to_json_dict() for x in facts]).encode(),
        )
        await process(store.pool, tenant.org_id)
        assert tenant.query("select * from unpriced_suspense")
        admin = await install_contract(store, tenant, at)
        invoice = Invoice(
            account=account,
            day=at.date(),
            lines=[Line(source_id="usage", nano=300000)],
            complete=True,
            exclusive=True,
            revision="initial",
            version=0,
            reason="provider invoice",
        )
        first = await reconcile(store.pool, admin, invoice)
        assert first["outcome"] == "provider_higher"
        assert first["adjustment"] == 300000
        assert await reconcile(store.pool, admin, invoice) == first
        # Duplicate import has no additional journal or history effect.
        reconciliation_versions = tenant.query(
            "select count(*) n from admin_history where resource='reconciliation'"
        )[0]["n"]
        assert reconciliation_versions == 1
        # Corrected invoice with a credit reverses the prior adjustment and reposts.
        corrected = invoice.model_copy(
            update={
                "version": 1,
                "revision": "corrected",
                "lines": [
                    Line(source_id="usage", nano=300000),
                    Line(source_id="credit", nano=-500, credit=True),
                ],
            }
        )
        second = await reconcile(store.pool, admin, corrected)
        assert second["outcome"] == "provider_higher"
        assert second["delta"] == 299500
        assert await reconcile(store.pool, admin, corrected) == second
        # Late E1 evidence is recovered after the reconciliation run and coordinates a new
        # aggregate correction rather than leaving the previous adjustment stale.
        body = Recovery(
            version=0,
            reason="Late unpriced provider usage",
            event=facts[1].event_id,
            expected_nano=300000,
        )
        assert await recover(store.pool, admin, rid, body) == "300000"
        latest = tenant.query(
            """select configuration from current_settings
            where resource='reconciliation' order by version desc limit 1"""
        )[0]["configuration"]
        assert latest["certain"] == 300000
        assert latest["delta"] == -500
        assert latest["outcome"] == "provider_lower"
        assert latest["adjustment"] == -500
        assert tenant.query("select state,charged_nano from reservations")[0] == {
            "state": "SETTLED_EXACT",
            "charged_nano": 300000,
        }
        assert (
            tenant.query("select count(*) n from journal where correction_of is not null")[0]["n"]
            >= 2
        )
        assert tenant.query("select sum(amount_nano) balance from postings") == [{"balance": 0}]
        assert tenant.query(
            """select sum(amount_nano)::bigint adjustment from postings p
            join ledger_accounts a using(org_id,account_id) where a.kind='unattributed'"""
        ) == [{"adjustment": -500}]
        assert tenant.query(
            """select count(*) n from journal where evidence_class='E3'
            and reservation_id is not null"""
        ) == [{"n": 0}]
        assert tenant.audit() == []
        # Recovery is idempotent and refuses to invent a second charge.
        with pytest.raises(ManagementError, match="suspense"):
            await recover(store.pool, admin, rid, body)
    finally:
        set_clock(tenant.database, None)


@pytest.mark.anyio
async def test_late_e1_after_provisional_reverses_provisional(
    tenant: Tenant, store: AdmissionStore
) -> None:
    at = datetime(2025, 5, 1, tzinfo=UTC)
    tenant.node(10 * USD)
    set_clock(tenant.database, at)
    try:
        await install_contract(store, tenant, at)
        rid = (
            await store.admit(
                tenant.org_id,
                admission(
                    500000,
                    provider="google",
                    model="gemini-2.5-flash",
                    api="generate_content",
                ),
            )
        ).reservation_id
        facts = settlement_facts(rid, at=at, instance=rid.hex)
        # Admit and expire without dispatching facts first: policy creates provisional.
        set_clock(tenant.database, at + timedelta(seconds=61))
        assert await store.sweep(tenant.org_id, 10) == 1
        set_clock(tenant.database, at + timedelta(days=4))
        await process(store.pool, tenant.org_id)
        assert tenant.query("select state,provisional_nano from reservations") == [
            {"state": "PROVISIONAL", "provisional_nano": 500000}
        ]
        assert tenant.query("select evidence_class from journal") == [
            {"evidence_class": "provisional_policy"}
        ]
        # Late provider fact arrives after the provisional policy entry.
        ingest_principal = Principal(tenant.org_id, "test", frozenset({Scope.INGEST}), None)
        await ingest(
            store.pool,
            ingest_principal,
            json.dumps([x.to_json_dict() for x in facts]).encode(),
        )
        await process(store.pool, tenant.org_id)
        assert tenant.query("select state,charged_nano,provisional_nano from reservations") == [
            {"state": "SETTLED_EXACT", "charged_nano": 300000, "provisional_nano": 0}
        ]
        assert (
            tenant.query(
                "select count(*) n from journal where evidence_class='provisional_policy'"
            )[0]["n"]
            >= 2
        )  # accrual and reversal
        assert tenant.query("select sum(amount_nano) balance from postings") == [{"balance": 0}]
        assert tenant.audit() == []
    finally:
        set_clock(tenant.database, None)
