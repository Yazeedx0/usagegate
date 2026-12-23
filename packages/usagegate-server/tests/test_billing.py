from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from builders import admission
from conftest import set_clock

from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.billing.evidence import Combined, Invoice
from usagegate_server.billing.service import combined, reconcile
from usagegate_server.billing.sources import Line
from usagegate_server.db.management import ManagementError, admin
from usagegate_server.management.models import Account
from usagegate_server.management.service import settings


@pytest.mark.anyio
async def test_month(tenant: Any, pool: Any) -> None:
    pepper = b"a" * 32
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    who = await Authenticator(pool, pepper).authenticate(key.token, Scope.ADMIN)
    account = uuid4()
    await settings(
        pool=pool,
        who=who,
        target=account,
        b=Account(provider="test", external_id="1", delay_hours=24, version=0, reason="test"),
    )
    for i in range(30):
        amount = (0, 100, -20)[i % 3]
        line = Line(source_id="bill", nano=amount)
        invoice = Invoice(
            account=account,
            day=date(2025, 1, 1) + timedelta(days=i),
            lines=[line, line],
            complete=True,
            exclusive=True,
            gross_without_discounts=True,
            revision="first",
            version=0,
            reason="test",
        )
        result = await reconcile(pool, who, invoice)
        assert result["outcome"] == ("matched", "provider_higher", "provider_lower")[i % 3]
        assert result["zero_candidate"] == (amount == 0)
        assert await reconcile(pool, who, invoice) == result
        revised = invoice.model_copy(
            update={"version": 1, "revision": "next", "lines": [Line(source_id="new", nano=4)]}
        )
        await reconcile(pool, who, revised)
    async with admin(pool, who) as c:
        row = await (
            await c.execute("""select sum(amount_nano) balance,
          sum(amount_nano) filter(where kind='unattributed') adjustment,
          count(p.reservation_id) allocated from postings p
          join ledger_accounts using(org_id,account_id)""")
        ).fetchone()
        assert row == {"balance": 0, "adjustment": 120, "allocated": 0}
        assert not await (
            await c.execute("select * from ug_financial_audit(%s)", (who.org_id,))
        ).fetchall()


@pytest.mark.anyio
async def test_aggregate_bound(tenant: Any, pool: Any, store: Any) -> None:
    tenant.node(1000)
    at = datetime(2025, 1, 1, tzinfo=UTC)
    try:
        set_clock(tenant.database, at)
        await store.admit(tenant.org_id, admission(40))
        set_clock(tenant.database, at + timedelta(minutes=5))
        assert await store.sweep(tenant.org_id, 10) == 1
    finally:
        set_clock(tenant.database, None)
    pepper = b"a" * 32
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    who = await Authenticator(pool, pepper).authenticate(key.token, Scope.ADMIN)
    account = uuid4()
    await settings(
        pool=pool,
        who=who,
        target=account,
        b=Account(provider="openai", external_id="1", delay_hours=24, version=0, reason="test"),
    )
    invoice = Invoice(
        account=account,
        day=at.date(),
        lines=[Line(source_id="scope", nano=0)],
        complete=True,
        exclusive=True,
        gross_without_discounts=True,
        revision="report",
        version=0,
        reason="test",
        resolve_zero=True,
        coverage_attestation="All keys covered, same scope and prices",
    )
    for amount in [-1, 1]:
        with pytest.raises(ManagementError, match="Inconclusive"):
            await reconcile(
                pool,
                who,
                invoice.model_copy(update={"lines": [Line(source_id="scope", nano=amount)]}),
            )
    result = await reconcile(pool, who, invoice)
    assert result["unresolved"] == 0
    assert tenant.query("select state from reservations") == [{"state": "SETTLED_RESOLVED"}]
    assert await reconcile(pool, who, invoice) == result
    assert tenant.audit() == []


@pytest.mark.anyio
async def test_combined(tenant: Any, pool: Any) -> None:
    pepper = b"q" * 32
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    who = await Authenticator(pool, pepper).authenticate(key.token, Scope.ADMIN)
    accounts = {}
    for amount in (20, 30):
        identifier = uuid4()
        await settings(
            pool=pool,
            who=who,
            target=identifier,
            b=Account(
                version=0, reason="test", provider="google", external_id=str(amount), delay_hours=1
            ),
        )
        accounts[identifier] = [Line(source_id="same", nano=amount)]
    body = Combined(
        version=0,
        reason="full",
        day=date(2025, 1, 1),
        accounts=accounts,
        exclusive=True,
        complete=True,
        revision="first",
        coverage_attestation="isolated",
    )
    result = await combined(pool, who, body)
    assert result["delta"] == 50
    assert await combined(pool, who, body) == result
    changed = body.model_copy(deep=True, update={"version": 1, "revision": "second"})
    changed.accounts[identifier].append(Line(source_id="credit", credit=True, nano=-10))
    assert (await combined(pool, who, changed))["delta"] == 40
    assert tenant.audit() == []
