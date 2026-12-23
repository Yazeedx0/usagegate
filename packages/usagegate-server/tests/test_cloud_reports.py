import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from conftest import Tenant

from usagegate_server.admission import Pool
from usagegate_server.backend.operations import Channel, Schedule, Stream, dispatch, tick
from usagegate_server.billing.cloud import bedrock, bigquery
from usagegate_server.db import jobs
from usagegate_server.db.alerts import anomalies, sync_failure
from usagegate_server.db.initial_admin import provision
from usagegate_server.db.management import history
from usagegate_server.db.management import tenant as tenant_connection
from usagegate_server.management.models import Account

DAY = date(2026, 1, 1)


def test_initial_admin(tenant: Tenant) -> None:
    dsn = tenant.database.owner_dsn
    provision(dsn, uuid4(), "owner", "example fixture only", create_name="Second")
    provision(dsn, tenant.org_id, "first", "example fixture only")
    with pytest.raises(ValueError, match="already initialized"):
        provision(dsn, tenant.org_id, "second", "example fixture only")


def test_aws() -> None:
    client = Mock()
    bucket = {
        "Estimated": False,
        "TimePeriod": {"Start": str(DAY), "End": "2026-01-02"},
        "Groups": [
            {
                "Keys": ["Usage"],
                "Metrics": {"UnblendedCost": {"Unit": "USD", "Amount": "0.000000003"}},
            }
        ],
    }
    client.get_cost_and_usage.side_effect = [
        {"ResultsByTime": [bucket], "NextPageToken": "next"},
        {"ResultsByTime": []},
    ]
    assert bedrock(client, DAY, "123")[0].nano == 3
    assert client.get_cost_and_usage.call_args.kwargs["NextPageToken"] == "next"
    client.get_cost_and_usage.side_effect = [{"ResultsByTime": [dict(bucket, Estimated=True)]}]
    with pytest.raises(ValueError, match="Incomplete"):
        bedrock(client, DAY, "123")


def test_google() -> None:
    client = Mock()
    client.query_and_wait.return_value = [
        {"currency": "USD", "gross": Decimal("1.000000001"), "adjustments": Decimal("-0.1")}
    ]
    lines = bigquery(client, DAY, "org.dataset.export", "proj", "service")
    assert sum(x.nano for x in lines) == 900000001
    assert lines[1].credit
    assert "project.id='proj'" in client.query_and_wait.call_args.args[0]
    with pytest.raises(ValueError, match="Invalid export table"):
        bigquery(client, DAY, "org.dataset.export` --", "proj", "service")
    client.query_and_wait.assert_called_once()


@pytest.mark.anyio
async def test_cursor(tenant: Tenant, pool: Pool) -> None:
    account = uuid4()
    org = tenant.org_id
    async with tenant_connection(pool, org) as c:
        await history(
            c,
            org,
            "test",
            "Account",
            str(account),
            body=Account(
                version=0, reason="Test", provider="google", external_id="p", delay_hours=0
            ),
        )
    schedule = Schedule(
        billing=[
            Stream(account=account, first=DAY, source="bigquery", exclusive=True, complete=True)
        ]
    )
    await asyncio.gather(*(tick(pool, org, schedule) for _ in range(4)))
    async with tenant_connection(pool, org) as c:
        job = await jobs.claim(c)
        assert job
        assert job["args"]["day"] == str(DAY)
        assert await jobs.claim(c) is None
        await jobs.finish(c, job, {"outcome": "matched"})
    await tick(pool, org, schedule)
    async with tenant_connection(pool, org) as c:
        job = await jobs.claim(c)
        assert job
        assert job["args"]["day"] == "2026-01-02"


@pytest.mark.anyio
async def test_worker_failed_channel(tenant: Tenant, pool: Pool, tmp_path: Path) -> None:
    async with tenant_connection(pool, tenant.org_id) as c:
        await history(
            c,
            tenant.org_id,
            "test",
            "channel",
            "missing",
            body=Channel(target="missing", enabled=True, version=0, reason="test"),
        )
        await sync_failure(c, tenant.org_id, "fixture")
    await anomalies(pool, tenant.org_id)
    await dispatch(pool, tenant.org_id, tmp_path)
    await dispatch(pool, tenant.org_id, tmp_path)
    assert tenant.query("select attempt,sent from alert_delivery") == [
        {"attempt": 1, "sent": False}
    ]
