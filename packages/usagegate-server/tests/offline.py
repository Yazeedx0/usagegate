import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from builders import USD, admission
from conftest import Tenant

from usagegate_core.admission import AdmissionRequest, BoundQuality, new_reservation_id
from usagegate_core.client_leases import LeaseRequest, LeaseSecret, OfflineCall
from usagegate_core.events import AttemptOutcome, Fact, FactKind, UsageFact
from usagegate_core.spool import Spool
from usagegate_core.usage import UsageStatus
from usagegate_server.admission import AdmissionStore, LeaseView, Pool
from usagegate_server.auth import Principal, Scope
from usagegate_server.db.poster import process
from usagegate_server.ingest import ingest

# 1000 input tokens of gemini-2.5-flash, the exact usage `Holder.settle` reports.
CALL_COST = 300_000
AT = datetime(2028, 1, 1, tzinfo=UTC)


def set_policy(
    tenant: Tenant,
    node: uuid.UUID,
    policy: str,
    *,
    amount: int | None = None,
    ttl: int | None = None,
    percent: int | None = None,
    acknowledged: bool = False,
) -> int:
    with psycopg.connect(tenant.database.app_dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT ug_set_failure_policy(%s,%s,%s,%s,%s,%s,%s)",
            (tenant.org_id, node, policy, acknowledged, amount, ttl, percent),
        ).fetchone()
    assert row is not None
    version: int = row[0]
    return version


def lease_policy(
    tenant: Tenant, node: uuid.UUID, amount: int, *, ttl: int = 600, percent: int = 100
) -> int:
    return set_policy(tenant, node, "client_lease", amount=amount, ttl=ttl, percent=percent)


@dataclass
class Holder:
    """One SDK instance: a real spool, a real grant and the real ingest path (no HTTP)."""

    tenant: Tenant
    store: AdmissionStore
    spool: Spool
    tags: Mapping[str, str] = field(default_factory=dict)
    at: datetime = AT
    secrets: dict[uuid.UUID, LeaseSecret] = field(default_factory=dict)
    intents: dict[uuid.UUID, uuid.UUID] = field(default_factory=dict)

    @property
    def pool(self) -> Pool:
        return self.store.pool

    @classmethod
    def new(cls, tenant: Tenant, store: AdmissionStore, tmp: Path, **fields: Any) -> "Holder":
        return cls(tenant, store, Spool.create(tmp), **fields)

    async def grant(self, *, subtree: uuid.UUID | None = None) -> LeaseView:
        lease_id = new_reservation_id()
        secret = LeaseSecret.new()
        self.spool.open_lease(lease_id, secret.return_key)
        request = LeaseRequest(
            lease_id=lease_id,
            tags=self.tags,
            holder_instance_id=self.spool.instance,
            verifier=secret.verifier,
        )
        try:
            lease = await self.store.grant_lease(self.tenant.org_id, request, subtree=subtree)
        except Exception:
            self.spool.return_lease(lease_id)
            raise
        self.secrets[lease_id] = secret
        self.spool.activate_lease(lease_id, lease.amount_nano)
        return lease

    async def renew(self, lease_id: uuid.UUID) -> LeaseView:
        return await self.store.renew_lease(
            self.tenant.org_id,
            lease_id,
            holder_instance_id=self.spool.instance,
            verifier=self.secrets[lease_id].verifier,
        )

    def _fact(self, rid: uuid.UUID, kind: FactKind, **fields: Any) -> Fact:
        return Fact(
            event_id=new_reservation_id(),
            instance_id=self.spool.instance,
            local_seq=1,
            sequence=1,
            reservation_id=rid,
            occurred_at=self.at,
            kind=kind,
            **fields,
        )

    def _call(self, bound: int, quality: str) -> OfflineCall:
        return OfflineCall(
            logical_call_id=uuid.uuid4(),
            bound_nano=bound,
            bound_quality=BoundQuality(quality),
            provider="google",
            api="generate_content",
            model="gemini-2.5-flash",
            lease_seconds=60,
        )

    def _dispatch(self, admission: Fact) -> uuid.UUID:
        rid = admission.reservation_id
        self.intents[rid] = new_reservation_id()
        intent = self._fact(rid, FactKind.ATTEMPT_INTENT, attempt_no=1, intent_id=self.intents[rid])
        self.spool.append(admission, intent)
        return rid

    def debit(self, lease: LeaseView, bound: int, *, quality: str = "verified") -> uuid.UUID:
        return self._dispatch(
            self._fact(
                new_reservation_id(),
                FactKind.LEASE_DEBIT,
                call=self._call(bound, quality),
                tags=tuple(sorted(self.tags.items())),
                lease_id=lease.lease_id,
                lease_seq=1,
            )
        )

    def unenforced(self, bound: int, activation: uuid.UUID) -> uuid.UUID:
        return self._dispatch(
            self._fact(
                new_reservation_id(),
                FactKind.UNENFORCED_CALL,
                call=self._call(bound, "verified"),
                tags=tuple(sorted(self.tags.items())),
                activation_id=activation,
            )
        )

    def settle(self, rid: uuid.UUID) -> None:
        """Exact usage of CALL_COST and the close of the call."""
        finish = self._fact(
            rid,
            FactKind.ATTEMPT_FINISHED,
            attempt_no=1,
            intent_id=self.intents[rid],
            outcome=AttemptOutcome.EXACT,
            usage=UsageFact(
                provider="google",
                api="generate_content",
                model_requested="gemini-2.5-flash",
                model="gemini-2.5-flash",
                status=UsageStatus.COMPLETE,
                confirmed=(("input.text", 1000),),
                occurred_at=self.at,
                source="response",
            ),
        )
        close = self._fact(rid, FactKind.RESERVATION_SETTLED, attempts=1, tags=())
        self.spool.append(replace(finish, sequence=2), replace(close, sequence=3))

    async def ship(self, *, subtree: uuid.UUID | None = None) -> int:
        end, body = self.spool.batch()
        if end:
            await ingest(self.pool, principal(self.tenant, subtree), body)
            self.spool.acknowledge(end)
        return end


def principal(tenant: Tenant, subtree: uuid.UUID | None = None) -> Principal:
    return Principal(
        org_id=tenant.org_id,
        key_id="test",
        scopes=frozenset({Scope.INGEST, Scope.ADMIT}),
        subtree=subtree,
    )


def later(seconds: int) -> datetime:
    return AT + timedelta(seconds=seconds)


def set_uncertain_policy(tenant: Tenant, seconds: int) -> None:
    with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
        conn.execute(
            "UPDATE usagegate.orgs SET uncertain_settle_after_seconds=%s WHERE org_id=%s",
            (seconds, tenant.org_id),
        )


class Caller(Holder):
    """An SDK instance whose calls are admitted online."""

    async def call(self, bound: int = USD, **fields: Any) -> AdmissionRequest:
        request = admission(bound, tags=dict(self.tags), **fields)
        await self.store.admit(self.tenant.org_id, request)
        return request

    def dispatched(self, rid: uuid.UUID) -> None:
        self.intents[rid] = new_reservation_id()
        self.spool.append(
            self._fact(rid, FactKind.ATTEMPT_INTENT, attempt_no=1, intent_id=self.intents[rid])
        )

    async def charged(self, bound: int = USD) -> AdmissionRequest:
        request = await self.call(bound)
        self.dispatched(request.reservation_id)
        self.settle(request.reservation_id)
        await self.ship()
        await self.posted()
        return request

    async def posted(self) -> None:
        while await process(self.pool, self.tenant.org_id):
            pass
