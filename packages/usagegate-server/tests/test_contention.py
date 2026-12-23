import uuid

import pytest
from builders import USD, admission
from conftest import Tenant

from usagegate_core.admission import AdmissionRequest, AdmissionResult, Decision
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.auth import Principal, Scope, issue_key
from usagegate_server.db.errors import ContentionError
from usagegate_server.db.management import ManagementError, admin
from usagegate_server.demo_traffic import _admit

pytestmark = pytest.mark.anyio


async def test_demo_traffic_retries_contention_with_the_same_identity(
    store: AdmissionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[uuid.UUID] = []

    async def busy(_org: uuid.UUID, request: AdmissionRequest) -> AdmissionResult:
        seen.append(request.reservation_id)
        if len(seen) < 3:
            raise ContentionError("lock timeout")
        return AdmissionResult(
            reservation_id=request.reservation_id,
            decision=Decision.ADMITTED,
            state="HELD",
            hold_nano=USD,
            deadline=None,
            denied_node=None,
            denied_reason=None,
            replay=False,
        )

    monkeypatch.setattr(store, "admit", busy)
    request = admission(USD)
    assert (await _admit(store, uuid.uuid4(), request)).decision is Decision.ADMITTED
    assert seen == [request.reservation_id] * 3


async def test_management_timeout_is_unavailable_not_a_conflict(tenant: Tenant, pool: Pool) -> None:
    issued = await issue_key(pool, b"p" * 32, tenant.org_id, frozenset({Scope.ADMIN}))
    who = Principal(tenant.org_id, issued.key_id, frozenset({Scope.ADMIN}), None)

    async def slow() -> None:
        async with admin(pool, who) as c:
            await c.execute("set local statement_timeout='20ms'")
            await c.execute("select pg_sleep(5)")

    with pytest.raises(ManagementError) as caught:
        await slow()
    assert caught.value.status == 503
