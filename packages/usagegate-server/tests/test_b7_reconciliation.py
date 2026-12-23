import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from builders import admission, settlement_facts
from conftest import Tenant, set_clock
from synthetic_contract import install_contract

from usagegate_server.admission import AdmissionStore
from usagegate_server.auth import Principal, Scope
from usagegate_server.billing.evidence import Invoice
from usagegate_server.billing.service import reconcile
from usagegate_server.billing.sources import Line
from usagegate_server.db.management import ManagementError
from usagegate_server.db.poster import process
from usagegate_server.ingest import ingest
from usagegate_server.management.models import Account
from usagegate_server.management.recovery import Recovery, recover
from usagegate_server.management.service import settings

# One month of real admissions and posted charges against synthetic E3 reports.


CASES = [
    ("matched", 0, "matched"),
    ("unmetered_key", 900, "provider_higher"),
    ("price_drift", 300, "provider_higher"),
    ("billed_timeout", 500, "provider_higher"),
    ("credit", -400, "provider_lower"),
    ("unbilled_timeout", 0, "matched"),
]


@pytest.mark.anyio
async def test_metered_month(tenant: Tenant, store: AdmissionStore) -> None:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    tenant.node(10**10)
    who = await install_contract(store, tenant, start + timedelta(days=30))
    account = uuid4()
    await settings(
        pool=store.pool,
        who=who,
        target=account,
        b=Account(
            provider="google", external_id="demo", delay_hours=24, version=0, reason="fixture"
        ),
    )
    try:
        for day in range(30):
            at = start + timedelta(days=day)
            set_clock(tenant.database, at)
            cause, delta, expected = CASES[day % len(CASES)]
            request = admission(
                500000, provider="google", model="gemini-2.5-flash", api="generate_content"
            )
            rid = (await store.admit(tenant.org_id, request)).reservation_id
            facts = settlement_facts(rid, at=at, instance=rid.hex)
            await ingest(store.pool, who, json.dumps([f.to_json_dict() for f in facts]).encode())
            await process(store.pool, tenant.org_id)
            if cause.endswith("timeout"):
                await store.admit(tenant.org_id, admission(500, provider="google"))
                set_clock(tenant.database, at + timedelta(seconds=61))
                assert await store.sweep(tenant.org_id, 100) == 1
            lines = [Line(source_id="usage", nano=300000)]
            if delta:
                lines.append(Line(source_id=cause, nano=delta, credit=delta < 0))
            invoice = Invoice(
                account=account,
                day=at.date(),
                lines=lines,
                complete=True,
                exclusive=True,
                gross_without_discounts=delta >= 0,
                revision="1",
                version=0,
                reason=cause,
                resolve_zero=cause == "unbilled_timeout",
                coverage_attestation="isolated synthetic traffic",
            )
            result = await reconcile(store.pool, who, invoice)
            assert result["certain"] == 300000
            assert result["outcome"] == expected
            assert result["unresolved"] == int(cause == "billed_timeout")
            assert await reconcile(store.pool, who, invoice) == result
    finally:
        set_clock(tenant.database, None)
    assert tenant.query("""select count(*) n from journal where evidence_class='E3'
       and reservation_id is not null""") == [{"n": 0}]
    assert tenant.query("select sum(amount_nano) balance from postings") == [{"balance": 0}]
    assert tenant.audit() == []


@pytest.mark.anyio
async def test_recovery(tenant: Tenant, store: AdmissionStore) -> None:
    at = datetime(2020, 1, 1, tzinfo=UTC)
    tenant.node(10**10)
    set_clock(tenant.database, at)
    try:
        rid = (
            await store.admit(
                tenant.org_id,
                admission(
                    500000, provider="google", model="gemini-2.5-flash", api="generate_content"
                ),
            )
        ).reservation_id
        facts = settlement_facts(rid, at=at, instance=rid.hex)
        who = Principal(tenant.org_id, "test", frozenset({Scope.INGEST}), None)
        await ingest(store.pool, who, json.dumps([x.to_json_dict() for x in facts]).encode())
        await process(store.pool, tenant.org_id)
        assert tenant.query("select * from unpriced_suspense")
        admin = await install_contract(store, tenant, at)
        body = Recovery(
            version=0, reason="Missing price", event=facts[1].event_id, expected_nano=300000
        )
        assert (
            await recover(store.pool, admin, rid, body.model_copy(update={"expected_nano": None}))
            == "300000"
        )
        assert tenant.query("select * from unpriced_suspense")
        with pytest.raises(ManagementError, match="estimate"):
            await recover(store.pool, admin, rid, body.model_copy(update={"expected_nano": 1}))
        assert await recover(store.pool, admin, rid, body) == "300000"
        with pytest.raises(ManagementError, match="suspense"):
            await recover(store.pool, admin, rid, body)
        assert tenant.query("select state,charged_nano from reservations") == [
            {"state": "SETTLED_EXACT", "charged_nano": 300000}
        ]
        assert tenant.query("select evidence_class from journal") == [{"evidence_class": "E1"}]
        assert tenant.audit() == []
    finally:
        set_clock(tenant.database, None)
