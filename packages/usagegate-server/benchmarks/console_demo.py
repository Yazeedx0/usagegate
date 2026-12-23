import asyncio
import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import uvicorn
from builders import USD, admission, settlement_facts
from conftest import Tenant, set_clock
from pg_harness import Database, create_database, install_test_clock, start_cluster
from synthetic_contract import MODELS, install_contract

from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Principal, Scope
from usagegate_server.billing.evidence import Invoice
from usagegate_server.billing.service import reconcile
from usagegate_server.billing.sources import Line
from usagegate_server.db.alerts import anomalies, evaluate
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.db.poster import audit, process
from usagegate_server.db.sessions import password_hash
from usagegate_server.ingest import ingest
from usagegate_server.management.models import Account, Policy
from usagegate_server.management.service import settings

# Run with PYTHONPATH=packages/usagegate-server/tests from the checkout.


async def seed_exceptions(tenant: Tenant, store: AdmissionStore, today: datetime) -> None:
    tenant.node(0, name="Exhausted campaign", selector={"campaign": "ended"})
    set_clock(tenant.database, today - timedelta(days=10))
    await store.admit(
        tenant.org_id, admission(USD, tags={"campaign": "ended", "customer": "demo-campaign"})
    )
    await store.admit(
        tenant.org_id, admission(USD, provider="openai", tags={"customer": "demo-campaign"})
    )
    at = today - timedelta(days=9)
    set_clock(tenant.database, at)
    await store.sweep(tenant.org_id, 10)
    rid = (
        await store.admit(
            tenant.org_id,
            admission(
                USD, provider="google", model="private-missing", tags={"customer": "demo-campaign"}
            ),
        )
    ).reservation_id
    a, b, d = settlement_facts(rid, at=at, instance=rid.hex)
    if b.usage:
        finish = replace(
            b, usage=replace(b.usage, model_requested="private-missing", model="private-missing")
        )
        who = Principal(tenant.org_id, "demo", frozenset({Scope.INGEST}), None)
        await ingest(
            store.pool, who, json.dumps([x.to_json_dict() for x in (a, finish, d)]).encode()
        )
        await process(store.pool, tenant.org_id)
    set_clock(tenant.database, today - timedelta(days=3))
    await process(store.pool, tenant.org_id)


def workspace(database: Database, password: str, name: str) -> Tenant:
    tenant = Tenant(database)
    salt = secrets.token_bytes(16)
    with psycopg.connect(database.admin_dsn) as conn:
        conn.execute("update usagegate.orgs set name=%s where org_id=%s", (name, tenant.org_id))
        conn.execute(
            "insert into usagegate.console_users(org_id,login,salt,digest) values(%s,'demo',%s,%s)",
            (tenant.org_id, salt, password_hash(password, salt)),
        )
    return tenant


async def scan(store: AdmissionStore, tenant: Tenant, days_back: int) -> None:
    await evaluate(store.pool, tenant.org_id)
    await anomalies(store.pool, tenant.org_id, days=days_back)


async def seed(
    database: Database, store: AdmissionStore, password: str, name: str, days_back: int = 30
) -> None:
    tenant = workspace(database, password, name)
    root = tenant.node(500 * USD, name="All projects")
    for project in ("AI Tutor", "Research"):
        tenant.node(300 * USD, parent=root, name=project, selector={"project": project})
    tenant.node(200 * USD, parent=root, name="Customers", selector={"customer": "*"})
    who = Principal(tenant.org_id, "demo", frozenset({Scope.INGEST}), None)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    admin = await install_contract(store, tenant, today)
    for days in reversed(range(days_back)):
        for hour in range(24) if days < 2 else range(0, 24, 6):
            index = hour % 4 if days < 2 else hour // 6
            at = today - timedelta(days=days) + timedelta(hours=hour)
            set_clock(database, at)
            project = "AI Tutor" if index else "Research"
            sequence = days * 4 + hour // 6
            provider, model = MODELS[sequence % len(MODELS)] if days > 2 else MODELS[0]
            api = {"google": "generate_content", "anthropic": "messages"}.get(
                provider, "chat.completions"
            )
            customer = sequence % 125 if days > 2 else index
            request = admission(
                10 * USD,
                provider=provider,
                api=api,
                model=model,
                tags={
                    "customer": f"customer-{customer}",
                    "project": project,
                    "feature": "search" if index else "summary",
                    "agent": "tutor" if index else "research",
                },
            )
            rid = (
                await store.admit(tenant.org_id, request, credential=admin.key_id)
            ).reservation_id
            a, b, d = settlement_facts(rid, at=at, instance=rid.hex)
            if not b.usage:
                raise RuntimeError("Missing usage")
            count = (index + 1) * (100000 if hour < 8 or hour >= 20 else 200000)
            if hour == 15:
                count += 1000000
            if days > 1:
                count *= 14 if days in {17, 48} else 4
                count = count * (50 + days * 13 % 65) // 100
            quantities = (("input.text", count),)
            if days > 2:
                quantities += (("input.cache_read.text", count // 4), ("output.text", count // 20))
            finish = replace(
                b,
                usage=replace(
                    b.usage,
                    provider=provider,
                    model=model,
                    api=api,
                    model_requested=model,
                    confirmed=quantities,
                    attributes={
                        "openai": (("service_tier", "default"),),
                        "anthropic": (
                            ("inference_geo", "global"),
                            ("service_tier", "standard"),
                            ("speed", "standard"),
                        ),
                    }.get(provider, ()),
                ),
            )
            events = [a, finish, d]
            if days == 0 and hour == 15:
                retry, second, _ = settlement_facts(rid, at=at, instance=rid.hex)
                events = [
                    a,
                    finish,
                    replace(retry, sequence=3, local_seq=3, attempt_no=2),
                    replace(
                        second,
                        sequence=4,
                        local_seq=4,
                        attempt_no=2,
                        usage=replace(b.usage, confirmed=(("input.text", 4700000),)),
                    ),
                    replace(d, sequence=5, local_seq=5, attempts=2),
                ]
            await ingest(store.pool, who, json.dumps([x.to_json_dict() for x in events]).encode())
            await process(store.pool, tenant.org_id)
    await seed_exceptions(tenant, store, today)
    set_clock(database, today + timedelta(hours=23))
    await store.admit(
        tenant.org_id,
        admission(
            USD,
            provider="google",
            model="gemini-2.5-flash",
            tags={"project": "Research", "customer": "customer-0"},
        ),
    )
    set_clock(database, today + timedelta(days=1))
    await store.sweep(tenant.org_id, 10)
    set_clock(database, None)
    await settings(
        pool=store.pool,
        who=admin,
        target=root,
        b=Policy(version=0, reason="Early warning", threshold=10),
    )
    await scan(store, tenant, days_back)
    account = uuid4()
    await settings(
        pool=store.pool,
        who=admin,
        target=account,
        b=Account(version=0, reason="Demo", provider="google", external_id="demo", delay_hours=1),
    )
    await reconcile(
        store.pool,
        admin,
        Invoice(
            account=account,
            day=today.date() - timedelta(days=2),
            revision="demo",
            version=0,
            reason="Simulated discrepancy",
            complete=True,
            exclusive=True,
            lines=[Line(source_id="export", nano=4 * USD)],
        ),
    )
    if await audit(store.pool, tenant.org_id):
        raise RuntimeError("Demo failed financial audit")
    print(name, tenant.org_id, flush=True)


async def main() -> None:
    cluster = start_cluster()
    try:
        database = create_database(cluster)
        install_test_clock(database)
        pool = create_pool(PoolSettings(conninfo=database.app_dsn))
        await pool.open(wait=True)
        try:
            store = AdmissionStore(pool)
            password = secrets.token_urlsafe(12)
            for name in ["Northstar", "Juniper"]:
                await seed(database, store, password, name)
            print("demo", password, flush=True)
            app = create_app(store, Authenticator(pool, secrets.token_bytes(32)))
            await uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=8391, access_log=False)
            ).serve()
        finally:
            await pool.close()
    finally:
        cluster.stop()


if __name__ == "__main__":
    asyncio.run(main())
