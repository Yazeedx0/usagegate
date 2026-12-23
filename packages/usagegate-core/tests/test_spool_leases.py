import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from usagegate_core.admission import BoundQuality, new_reservation_id
from usagegate_core.client_leases import (
    LeaseRequest,
    LeaseSecret,
    OfflineCall,
    local_lifetime_ns,
)
from usagegate_core.events import Fact, FactError, FactKind
from usagegate_core.spool import LeaseUnavailableError, Spool

SECRET = LeaseSecret(b"\x01" * 32)


def call(bound: int) -> OfflineCall:
    return OfflineCall(
        logical_call_id=uuid.UUID(int=7),
        bound_nano=bound,
        bound_quality=BoundQuality.VERIFIED,
        provider="openai",
        api="chat.completions",
        model="gpt-5",
        lease_seconds=60,
    )


def fact(kind: FactKind, rid: uuid.UUID | None = None, **fields: Any) -> Fact:
    return Fact(
        event_id=new_reservation_id(),
        instance_id="i",
        local_seq=1,
        sequence=1,
        reservation_id=rid or new_reservation_id(),
        occurred_at=datetime(2028, 1, 1, tzinfo=UTC),
        kind=kind,
        **fields,
    )


def debit(lease_id: uuid.UUID, bound: int) -> tuple[Fact, Fact]:
    admission = fact(
        FactKind.LEASE_DEBIT, call=call(bound), tags=(("a", "b"),), lease_id=lease_id, lease_seq=1
    )
    intent = fact(
        FactKind.ATTEMPT_INTENT,
        admission.reservation_id,
        attempt_no=1,
        intent_id=new_reservation_id(),
    )
    return admission, intent


def queued(spool: Spool) -> list[Fact]:
    return [Fact.from_json_dict(item) for item in json.loads(spool.batch()[1])]


@pytest.fixture
def spool(tmp_path: Path) -> Iterator[Spool]:
    opened = Spool.create(tmp_path)
    yield opened
    opened.close()


@pytest.fixture
def lease(spool: Spool) -> uuid.UUID:
    lease_id = new_reservation_id()
    spool.open_lease(lease_id, SECRET.return_key)
    spool.activate_lease(lease_id, 100)
    return lease_id


class TestFacts:
    @pytest.mark.parametrize(
        "item",
        [
            debit(new_reservation_id(), 10**18)[0],
            fact(FactKind.LEASE_RETURNED, lease_seq=0, return_key=SECRET.return_key.hex()),
            fact(
                FactKind.UNENFORCED_CALL,
                call=call(1),
                tags=(("customer", "c"),),
                activation_id=new_reservation_id(),
            ),
        ],
        ids=lambda item: item.kind.value,
    )
    def test_offline_facts_round_trip_without_loss(self, item: Fact) -> None:
        again = Fact.from_json_dict(json.loads(item.canonical_json()))
        assert again == item
        assert again.payload_hash() == item.payload_hash()

    @pytest.mark.parametrize(
        ("kind", "missing"),
        [
            (FactKind.LEASE_DEBIT, "call"),
            (FactKind.LEASE_DEBIT, "lease_id"),
            (FactKind.LEASE_RETURNED, "return_key"),
            (FactKind.UNENFORCED_CALL, "activation_id"),
        ],
    )
    def test_incomplete_facts_are_refused(self, kind: FactKind, missing: str) -> None:
        complete: dict[FactKind, dict[str, Any]] = {
            FactKind.LEASE_DEBIT: {
                "call": call(1),
                "tags": (),
                "lease_id": new_reservation_id(),
                "lease_seq": 1,
            },
            FactKind.LEASE_RETURNED: {"lease_seq": 0, "return_key": "ab" * 32},
            FactKind.UNENFORCED_CALL: {
                "call": call(1),
                "tags": (),
                "activation_id": new_reservation_id(),
            },
        }
        fields = complete[kind]
        fact(kind, **fields)
        with pytest.raises(FactError):
            fact(kind, **{name: value for name, value in fields.items() if name != missing})


class TestSecrets:
    def test_the_verifier_reveals_neither_the_secret_nor_the_return_key(self) -> None:
        secret = LeaseSecret.new()
        assert len({secret.value, secret.return_key, secret.verifier}) == 3
        assert secret.value.hex() not in repr(secret)
        request = LeaseRequest(
            lease_id=new_reservation_id(),
            tags={},
            holder_instance_id="i",
            verifier=secret.verifier,
        )
        assert secret.value.hex() not in repr(request)

    def test_the_local_lifetime_is_shorter_than_the_granted_one(self) -> None:
        for lifetime_ms in (1, 30_000, 600_000, 86_400_000):
            local = local_lifetime_ns(lifetime_ms)
            assert local <= max(0, lifetime_ms * 1_000_000 - 2_000_000_000)


@pytest.mark.invariant("LS1")
class TestDebits:
    def test_debits_are_numbered_and_never_exceed_the_lease(
        self, spool: Spool, lease: uuid.UUID
    ) -> None:
        spool.append(*debit(lease, 60))
        with pytest.raises(LeaseUnavailableError):
            spool.append(*debit(lease, 41))
        spool.append(*debit(lease, 40))
        facts = queued(spool)
        assert [f.lease_seq for f in facts if f.kind is FactKind.LEASE_DEBIT] == [1, 2]
        assert [f.local_seq for f in facts] == [1, 2, 3, 4]  # the refused group left no trace

    def test_a_debit_and_its_intent_commit_together(self, spool: Spool, lease: uuid.UUID) -> None:
        admission, intent = debit(lease, 60)
        spool.append(*debit(lease, 10))
        # The cast matters: Debian and Ubuntu build SQLite so that LIKE never matches a BLOB.
        spool.db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON queue "
            "WHEN CAST(NEW.body AS TEXT) LIKE '%attempt_intent%' "
            "BEGIN SELECT RAISE(ABORT,'disk'); END"
        )
        with pytest.raises(sqlite3.Error):
            spool.append(admission, intent)
        assert len(queued(spool)) == 2
        assert spool.db.execute("SELECT used,seq FROM leases").fetchall() == [(10, 1)]

    def test_a_lease_is_unusable_before_activation_and_after_return(self, spool: Spool) -> None:
        lease_id = new_reservation_id()
        spool.open_lease(lease_id, SECRET.return_key)
        with pytest.raises(LeaseUnavailableError):
            spool.append(*debit(lease_id, 1))
        spool.activate_lease(lease_id, 5)
        spool.append(*debit(lease_id, 1))
        spool.return_lease(lease_id)
        spool.return_lease(lease_id)
        with pytest.raises(LeaseUnavailableError):
            spool.append(*debit(lease_id, 1))
        [returned] = [f for f in queued(spool) if f.kind is FactKind.LEASE_RETURNED]
        assert (returned.lease_seq, returned.return_key) == (1, SECRET.return_key.hex())

    def test_an_open_lease_keeps_the_file(self, spool: Spool, lease: uuid.UUID) -> None:
        assert not spool.retire()
        spool.return_lease(lease)
        spool.acknowledge(spool.batch()[0])
        assert spool.retire()


@pytest.mark.invariant("LS3")
class TestAdoption:
    def test_an_adopter_returns_leases_and_never_debits(self, tmp_path: Path) -> None:
        dead = Spool.create(tmp_path)
        lease_id = new_reservation_id()
        dead.open_lease(lease_id, SECRET.return_key)
        dead.activate_lease(lease_id, 100)
        dead.append(*debit(lease_id, 30))
        dead.close()
        [adopted] = Spool.adopt_available(tmp_path)
        assert [f.kind for f in queued(adopted)] == [
            FactKind.LEASE_DEBIT,
            FactKind.ATTEMPT_INTENT,
            FactKind.LEASE_RETURNED,
        ]
        with pytest.raises(RuntimeError, match="adopted"):
            adopted.append(*debit(lease_id, 1))
        with pytest.raises(RuntimeError, match="adopted"):
            adopted.open_lease(new_reservation_id(), SECRET.return_key)
        adopted.close()

    def test_a_spool_from_before_client_leases_is_adopted(self, tmp_path: Path) -> None:
        old = Spool.create(tmp_path)
        waiting, dispatched = new_reservation_id(), new_reservation_id()
        old.track(waiting)
        old.track(dispatched)
        old.append(
            fact(FactKind.ATTEMPT_INTENT, dispatched, attempt_no=1, intent_id=new_reservation_id())
        )
        old.db.execute("DROP TABLE leases")  # the 0.x file format
        old.close()
        [adopted] = Spool.adopt_available(tmp_path)
        facts = queued(adopted)
        assert [(f.kind, f.reservation_id) for f in facts] == [
            (FactKind.ATTEMPT_INTENT, dispatched),
            (FactKind.RESERVATION_RELEASED, waiting),
        ]
        adopted.acknowledge(adopted.batch()[0])
        assert adopted.retire()

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
    def test_a_forked_child_cannot_debit(self, spool: Spool, lease: uuid.UUID) -> None:
        pid = os.fork()
        if pid == 0:
            try:
                spool.append(*debit(lease, 1))
            except RuntimeError:
                os._exit(0)
            os._exit(1)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        assert queued(spool) == []


def test_the_effective_durability_settings(spool: Spool) -> None:
    def pragma(name: str) -> object:
        return spool.db.execute(f"PRAGMA {name}").fetchone()[0]

    assert pragma("journal_mode") == "wal"
    assert pragma("synchronous") == 2  # FULL
    assert pragma("fullfsync") == 1
    assert pragma("checkpoint_fullfsync") == 1
