import asyncio
import json
import os
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from sdk_harness import (
    FakeAdmission,
    admission_fixture,  # noqa: F401 - pytest fixtures
    anyio_backend_fixture,  # noqa: F401
    async_client,
    by_kind,
    client,
    manual,
    no_sleep,
    spool_facts,
)

import usagegate
from usagegate import retry
from usagegate.errors import AdmissionRejected, EnforcementUnavailable, SpoolUnavailable
from usagegate.leases import MAX_SCOPES, POLICY_MAX_AGE_NS, SECOND_NS, LeaseManager
from usagegate_core.admission import BoundQuality
from usagegate_core.client_leases import FailurePolicy, LeaseSecret
from usagegate_core.events import Fact, FactKind
from usagegate_core.spool import Spool

BOUND = 1_000_000
VERIFIED = BoundQuality.VERIFIED


@dataclass
class ControlServer:
    """Policy and lease endpoints, in memory. The real ones are tested in test_client_leases.py."""

    policy: str = "client_lease"
    amount: int = 10 * BOUND
    lifetime_ms: int = 600_000
    strict: bool = False
    suspended: bool = False
    selector_keys: list[str] = field(default_factory=lambda: ["team"])
    down: bool = False
    refuse: str | None = None
    """Error code for grants and renewals."""
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        path = request.url.path
        self.calls.append((path, body))
        if self.down:
            raise httpx.ConnectError("down")
        if path == "/v1/failure-policy":
            leased = self.policy == "client_lease"
            return httpx.Response(
                200,
                json={
                    "policy": self.policy,
                    "strict": self.strict,
                    "suspended": self.suspended,
                    "lease_amount_nano": self.amount if leased else None,
                    "lease_ttl_seconds": 600 if leased else None,
                    "selector_keys": self.selector_keys,
                },
            )
        if self.refuse:
            return httpx.Response(422, json={"error": {"code": self.refuse, "message": ""}})
        lease_id = body.get("lease_id") or path.split("/")[3]
        return httpx.Response(
            200,
            json={
                "lease_id": lease_id,
                "state": "HELD",
                "amount_nano": self.amount,
                "lifetime_ms": self.lifetime_ms,
                "expires_at": "2028-01-01T00:00:00+00:00",
                "strict": self.strict,
                "selector_keys": self.selector_keys,
                "replay": False,
            },
        )

    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="http://ug", transport=httpx.MockTransport(self.handle))

    def count(self, suffix: str) -> int:
        return sum(path.endswith(suffix) for path, _ in self.calls)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000 * SECOND_NS

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds * SECOND_NS


@dataclass
class Bench:
    server: ControlServer
    clock: Clock
    manager: LeaseManager

    async def step(self, times: int = 1) -> None:
        async with self.server.http() as http:
            for _ in range(times):
                await self.manager.step(http)

    async def warm(self, tags: Mapping[str, str]) -> None:
        """Learn the policy of a selection and, under client_lease, obtain its lease."""
        self.manager.claim(tags, BOUND, VERIFIED)
        await self.step()


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    clock = Clock()
    spool = Spool.create(tmp_path / "spool")
    manager = LeaseManager(spool, client_leases=True, fail_open=True, clock=clock)
    yield Bench(ControlServer(), clock, manager)
    spool.close()


def queued(spool: Spool) -> list[Fact]:
    return [Fact.from_json_dict(item) for item in json.loads(spool.batch()[1])]


TEAM = {"team": "a"}


@pytest.mark.anyio
class TestManager:
    async def test_a_lease_is_shared_by_calls_of_the_same_budget_chain(self, bench: Bench) -> None:
        tags = {"team": "a", "request": "1"}
        assert bench.manager.claim(tags, BOUND, VERIFIED) is None  # nothing known yet
        await bench.step()
        first = bench.manager.claim({"team": "a", "request": "2"}, BOUND, VERIFIED)
        second = bench.manager.claim(TEAM, BOUND, VERIFIED)
        assert first is not None
        assert second is not None
        assert first.lease_id == second.lease_id
        assert bench.manager.claim({"team": "b"}, BOUND, VERIFIED) is None
        [grant] = [b for p, b in bench.server.calls if p == "/v1/client-leases"]
        assert grant["tags"] == TEAM
        assert grant["holder_instance_id"] == bench.manager.spool.instance
        assert bench.manager.status().lease_remaining_nano == 8 * BOUND

    async def test_capacity_is_never_exceeded_and_is_refilled_ahead(self, bench: Bench) -> None:
        await bench.warm(TEAM)
        for _ in range(6):
            assert bench.manager.claim(TEAM, BOUND, VERIFIED) is not None
        await bench.step()  # less than half left: a successor is granted before exhaustion
        assert bench.server.count("client-leases") == 2
        await bench.step()
        assert bench.server.count("client-leases") == 2
        claimed = 0
        while bench.manager.claim(TEAM, BOUND, VERIFIED) is not None:
            claimed += 1
        assert claimed == 14  # 4 + 10
        assert bench.manager.status().lease_remaining_nano == 0

    async def test_a_lease_too_small_for_a_call_gives_way_to_its_successor(
        self, bench: Bench
    ) -> None:
        await bench.warm(TEAM)
        first = bench.manager.claim(TEAM, 7 * BOUND, VERIFIED)
        await bench.step()
        second = bench.manager.claim(TEAM, 7 * BOUND, VERIFIED)
        assert first is not None
        assert second is not None
        assert first.lease_id != second.lease_id
        await bench.step()
        [returned] = queued(bench.manager.spool)
        assert (returned.kind, returned.reservation_id) == (
            FactKind.LEASE_RETURNED,
            first.lease_id,
        )

    async def test_strict_leases_only_cover_verified_bounds(self, bench: Bench) -> None:
        bench.server.strict = True
        await bench.warm(TEAM)
        assert bench.manager.claim(TEAM, BOUND, BoundQuality.PROVISIONAL) is None
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is not None

    @pytest.mark.invariant("LS3")
    async def test_debits_stop_at_the_local_deadline(self, bench: Bench) -> None:
        await bench.warm(TEAM)
        bench.manager.claim(TEAM, BOUND, VERIFIED)
        bench.server.down = True
        bench.clock.advance(591)  # 600 s minus 1 % drift minus 2 s = 592 s
        await bench.step()
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is not None
        bench.clock.advance(1)
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is None
        await bench.step()
        assert by_kind(queued(bench.manager.spool)) == ["lease_returned"]

    async def test_the_lifetime_counts_from_before_the_request(self, bench: Bench) -> None:
        """A grant that took 500 s to answer must not be used for 592 s after the answer."""
        original = bench.server.handle

        def slow(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/client-leases":
                bench.clock.advance(500)
            return original(request)

        bench.manager.claim(TEAM, BOUND, VERIFIED)
        async with httpx.AsyncClient(
            base_url="http://ug", transport=httpx.MockTransport(slow)
        ) as http:
            await bench.manager.step(http)
        bench.clock.advance(91)
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is not None
        bench.clock.advance(1)
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is None

    async def test_used_leases_are_renewed_and_idle_ones_returned(self, bench: Bench) -> None:
        await bench.warm(TEAM)
        bench.manager.claim(TEAM, BOUND, VERIFIED)
        bench.clock.advance(300)
        await bench.step()
        assert bench.server.count("/renew") == 1
        secret = bytes.fromhex(bench.server.calls[-1][1]["secret"])
        grant = next(b for p, b in bench.server.calls if p == "/v1/client-leases")
        assert LeaseSecret(secret).verifier.hex() == grant["verifier"]
        bench.clock.advance(300)  # unused since the renewal
        await bench.step(2)
        assert bench.server.count("/renew") == 1
        assert by_kind(queued(bench.manager.spool)) == ["lease_returned"]
        assert bench.server.count("client-leases") == 1  # and not requested again while idle

    async def test_a_refused_renewal_ends_the_lease_at_once(self, bench: Bench) -> None:
        await bench.warm(TEAM)
        bench.manager.claim(TEAM, BOUND, VERIFIED)
        bench.server.refuse = "lease_policy"
        bench.clock.advance(300)
        await bench.step()
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is None
        assert by_kind(queued(bench.manager.spool)) == ["lease_returned"]

    async def test_a_refused_or_unanswered_grant_is_returned_and_backed_off(
        self, bench: Bench
    ) -> None:
        bench.server.refuse = "lease_capacity"
        await bench.warm(TEAM)
        await bench.step(3)
        assert bench.server.count("client-leases") == 1
        assert by_kind(queued(bench.manager.spool)) == ["lease_returned"]
        bench.server.refuse = None
        bench.clock.advance(5)
        await bench.step()
        assert bench.manager.claim(TEAM, BOUND, VERIFIED) is not None

    async def test_new_selector_keys_regroup_and_return_leases(self, bench: Bench) -> None:
        await bench.warm(TEAM)
        bench.server.selector_keys = ["team", "user"]
        bench.manager.claim(TEAM, BOUND, VERIFIED)
        bench.clock.advance(61)
        bench.manager.claim(TEAM, BOUND, VERIFIED)
        await bench.step()
        assert by_kind(queued(bench.manager.spool)) == ["lease_returned"]
        await bench.warm({"team": "a", "user": "u"})
        assert bench.server.calls[-1][1]["tags"] == {"team": "a", "user": "u"}

    async def test_tracked_selections_are_bounded(self, bench: Bench) -> None:
        for i in range(MAX_SCOPES + 5):
            bench.manager.claim({"team": str(i)}, BOUND, VERIFIED)
        assert len(bench.manager._scopes) == MAX_SCOPES
        bench.clock.advance(601)
        assert bench.manager.claim({"team": "new"}, BOUND, VERIFIED) is None
        assert len(bench.manager._scopes) == 1

    async def test_fail_open_needs_the_policy_the_opt_in_and_a_recent_answer(
        self, bench: Bench
    ) -> None:
        bench.server.policy = "fail_open"
        assert bench.manager.unenforced(TEAM, BOUND, "admission") is None  # not learned
        await bench.step()
        bench.manager.fail_open = False
        assert bench.manager.unenforced(TEAM, BOUND, "admission") is None  # not opted in
        bench.manager.fail_open = True
        activation = bench.manager.unenforced(TEAM, BOUND, "admission")
        assert activation is not None
        assert bench.manager.unenforced(TEAM, BOUND, "admission") == activation
        status = bench.manager.status()
        assert (status.fail_open_active, status.unenforced_calls) == (True, 2)
        assert status.unenforced_bound_nano == 2 * BOUND
        await bench.step()  # the server answers again: the episode ends
        assert not bench.manager.status().fail_open_active
        bench.clock.now += POLICY_MAX_AGE_NS + 1
        assert bench.manager.unenforced(TEAM, BOUND, "admission") is None  # outdated

    @pytest.mark.parametrize("policy", ["fail_closed", "client_lease"])
    async def test_other_policies_never_fail_open(self, bench: Bench, policy: str) -> None:
        bench.server.policy = policy
        await bench.warm(TEAM)
        assert bench.manager.unenforced(TEAM, BOUND, "admission") is None

    async def test_a_suspended_budget_never_fails_open(self, bench: Bench) -> None:
        bench.server.policy, bench.server.suspended = "fail_open", True
        await bench.warm(TEAM)
        assert bench.manager.policy(TEAM) is FailurePolicy.FAIL_CLOSED
        assert bench.manager.unenforced(TEAM, BOUND, "admission") is None

    async def test_an_unusable_answer_revokes_the_known_policy(self, bench: Bench) -> None:
        bench.server.policy = "fail_open"
        await bench.warm(TEAM)
        assert bench.manager.policy(TEAM) is FailurePolicy.FAIL_OPEN
        bench.server.policy = "something_new"
        bench.clock.advance(61)
        bench.manager.claim(TEAM, BOUND, VERIFIED)
        before = bench.server.count("/failure-policy")
        await bench.step(3)
        assert bench.server.count("/failure-policy") == before + 1  # backed off
        assert bench.manager.policy(TEAM) is FailurePolicy.FAIL_CLOSED

    async def test_an_outage_is_probed_with_backoff(self, bench: Bench) -> None:
        bench.server.policy = "fail_open"
        await bench.warm(TEAM)
        bench.server.down = True
        bench.manager.unenforced(TEAM, BOUND, "admission")
        before = len(bench.server.calls)
        await bench.step(10)
        assert len(bench.server.calls) == before + 1

    async def test_closing_returns_every_lease(self, bench: Bench) -> None:
        await bench.warm(TEAM)
        await bench.warm({"team": "b"})
        bench.manager.close()
        assert by_kind(queued(bench.manager.spool)) == ["lease_returned"] * 2


# ---------------------------------------------------------------------- through the client


def attach(ug: usagegate.Client | usagegate.AsyncClient, server: ControlServer) -> Bench:
    """Give an unshipped client a manager driven by the test instead of the shipper thread."""
    clock = Clock()
    manager = LeaseManager(ug.runtime.spool, client_leases=True, fail_open=True, clock=clock)
    ug.runtime._leases = manager
    return Bench(server, clock, manager)


@pytest.fixture(name="leased")
def leased_fixture(tmp_path: Path, admission: FakeAdmission) -> tuple[usagegate.Client, Bench]:
    ug = client(tmp_path, admission, tags=TEAM, admission_timeout=0.0)
    bench = attach(ug, ControlServer())
    asyncio.run(bench.warm(TEAM))
    return ug, bench


def one_call(ug: usagegate.Client) -> usagegate.Reservation:
    with ug.reserve(manual()) as reservation:
        for attempt in reservation.attempts():
            with attempt:
                pass
        reservation.settle(None)
    return reservation


def test_a_leased_call_needs_no_network_and_is_one_transaction(
    leased: tuple[usagegate.Client, Bench], admission: FakeAdmission, tmp_path: Path
) -> None:
    ug, bench = leased
    reservation = one_call(ug)
    assert admission.requests == []
    facts = spool_facts(tmp_path / "spool")
    assert by_kind(facts) == [
        "lease_debit",
        "attempt_intent",
        "attempt_finished:uncertain",
        "reservation_settled",
    ]
    debit = facts[0]
    assert debit.call is not None
    assert (debit.reservation_id, debit.lease_seq, debit.call.bound_nano) == (
        reservation.reservation_id,
        1,
        BOUND,
    )
    assert debit.tags == (("team", "a"),)
    assert bench.manager.status().lease_remaining_nano == 9 * BOUND


def test_a_reservation_opens_only_once(
    leased: tuple[usagegate.Client, Bench], admission: FakeAdmission
) -> None:
    ug, _bench = leased
    reservation = ug.reserve(manual())
    with reservation:
        pass
    with pytest.raises(usagegate.UsageError):
        reservation.open()
    ug.runtime._leases = None
    direct = ug.reserve(manual())
    with direct:
        pass  # abandoned: the proof that nothing was dispatched is durable
    with pytest.raises(usagegate.UsageError):
        direct.open()
    assert len(admission.requests) == 1


def test_an_unused_leased_reservation_leaves_no_trace(
    leased: tuple[usagegate.Client, Bench], tmp_path: Path
) -> None:
    ug, bench = leased
    with ug.reserve(manual()):
        pass
    assert spool_facts(tmp_path / "spool") == []
    assert bench.manager.status().lease_remaining_nano == 10 * BOUND


def test_a_returned_lease_falls_back_to_direct_admission(
    leased: tuple[usagegate.Client, Bench], admission: FakeAdmission, tmp_path: Path
) -> None:
    """The return can win the race between the in-memory claim and the durable debit."""
    ug, bench = leased
    with ug.reserve(manual()) as reservation:
        bench.manager.close()
        for attempt in reservation.attempts():
            with attempt:
                pass
        reservation.settle(None)
    assert admission.requests == ["/v1/admissions"]
    assert "lease_debit" not in by_kind(spool_facts(tmp_path / "spool"))


def test_an_outage_without_enough_lease_capacity_fails_closed(
    leased: tuple[usagegate.Client, Bench], admission: FakeAdmission
) -> None:
    ug, _ = leased
    admission.fail_statuses = [503] * 100
    for _ in range(10):
        one_call(ug)
    with pytest.raises(EnforcementUnavailable) as caught, ug.reserve(manual()):
        pytest.fail("dispatched beyond the lease")
    assert caught.value.policy == "client_lease"


class ProviderError(Exception):
    """A complete provider response that is retryable and may have been billed."""

    status_code = 500


def test_a_retry_beyond_the_hold_uses_a_new_debit_of_the_same_call(
    leased: tuple[usagegate.Client, Bench], admission: FakeAdmission, tmp_path: Path
) -> None:
    ug, _ = leased
    ug._sleep = no_sleep()
    numbers = []
    with ug.reserve(manual()) as reservation:
        for attempt in reservation.attempts(profile=retry.OPENAI, max_retries=2):
            with attempt:
                numbers.append(attempt.number)
                if attempt.number < 3:
                    raise ProviderError  # may have been billed: its hold stays
        reservation.settle(None)
    assert numbers == [1, 2, 3]
    assert admission.requests == []
    facts = spool_facts(tmp_path / "spool")
    debits = [f for f in facts if f.kind is FactKind.LEASE_DEBIT]
    assert [d.lease_seq for d in debits] == [1, 2, 3]
    assert len({d.reservation_id for d in debits}) == 3
    assert len({d.call.logical_call_id for d in debits if d.call}) == 1
    closes = [f for f in facts if f.kind is FactKind.RESERVATION_SETTLED]
    assert [c.attempts for c in closes] == [1, 1, 1]
    assert {f.attempt_no for f in facts if f.kind is FactKind.ATTEMPT_INTENT} == {1}


class TestFailOpen:
    @pytest.fixture(name="opened")
    def opened_fixture(
        self, tmp_path: Path, admission: FakeAdmission
    ) -> tuple[usagegate.Client, Bench]:
        ug = client(tmp_path, admission, tags=TEAM, admission_timeout=0.0)
        bench = attach(ug, ControlServer(policy="fail_open"))
        asyncio.run(bench.warm(TEAM))
        return ug, bench

    def test_an_outage_dispatches_and_records_unenforced_calls(
        self,
        opened: tuple[usagegate.Client, Bench],
        admission: FakeAdmission,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        ug, bench = opened
        one_call(ug)
        assert admission.requests == ["/v1/admissions"]  # healthy: enforced as usual
        admission.fail_statuses = [503] * 100
        one_call(ug)
        one_call(ug)  # the episode is known: no second wait for the dead server
        assert len(admission.requests) == 2
        facts = spool_facts(tmp_path / "spool")
        calls = [f for f in facts if f.kind is FactKind.UNENFORCED_CALL]
        assert len(calls) == 2
        assert len({c.activation_id for c in calls}) == 1
        # The admission that may have committed is proven undispatched, under its own id.
        [abandoned] = [f for f in facts if f.kind is FactKind.RESERVATION_ABANDONED]
        assert abandoned.reservation_id not in {c.reservation_id for c in calls}
        assert "WITHOUT budget enforcement" in caplog.text
        assert ug.enforcement_status().unenforced_calls == 2
        asyncio.run(bench.step())
        admission.fail_statuses = []
        one_call(ug)
        assert ug.enforcement_status().unenforced_calls == 2
        assert "enforcement resumed after 2 unenforced calls" in caplog.text

    def test_denials_and_rejections_never_fail_open(
        self, opened: tuple[usagegate.Client, Bench], admission: FakeAdmission
    ) -> None:
        ug, _ = opened
        admission.deny_all = True
        with pytest.raises(usagegate.BudgetExceeded), ug.reserve(manual()):
            pytest.fail("dispatched after a denial")
        admission.fail_statuses = [403]  # e.g. an operator paused admission
        with pytest.raises(AdmissionRejected), ug.reserve(manual()):
            pytest.fail("dispatched after a rejection")
        assert ug.enforcement_status().unenforced_calls == 0

    def test_an_outage_during_a_retry_continues_the_call(
        self,
        opened: tuple[usagegate.Client, Bench],
        admission: FakeAdmission,
        tmp_path: Path,
    ) -> None:
        ug, _ = opened
        ug._sleep = no_sleep()
        with ug.reserve(manual()) as reservation:
            for attempt in reservation.attempts(profile=retry.OPENAI, max_retries=1):
                with attempt:
                    if attempt.number == 1:
                        admission.fail_statuses = [503] * 100
                        raise ProviderError
            reservation.settle(None)
        kinds = by_kind(spool_facts(tmp_path / "spool"))
        assert kinds == [
            "attempt_intent",
            "attempt_finished:uncertain",
            "reservation_settled",
            "unenforced_call",
            "attempt_intent",
            "attempt_finished:uncertain",
            "reservation_settled",
        ]

    @pytest.mark.parametrize(
        "error", [OSError("spool full"), sqlite3.OperationalError("database or disk is full")]
    )
    def test_an_unwritable_spool_keeps_facts_in_memory_until_it_recovers(
        self,
        opened: tuple[usagegate.Client, Bench],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        error: Exception,
    ) -> None:
        ug, bench = opened

        def full(_self: Spool) -> None:
            raise error

        with monkeypatch.context() as broken:
            broken.setattr(Spool, "_capacity", full)
            one_call(ug)
            one_call(ug)
            assert spool_facts(tmp_path / "spool") == []
            assert ug.enforcement_status().unwritten_facts == 8
            asyncio.run(bench.step())
            assert ug.enforcement_status().fail_open_active
        asyncio.run(bench.step())
        assert (
            by_kind(spool_facts(tmp_path / "spool"))
            == [
                "unenforced_call",
                "attempt_intent",
                "attempt_finished:uncertain",
                "reservation_settled",
            ]
            * 2
        )
        assert not ug.enforcement_status().fail_open_active

    def test_an_unwritable_spool_refuses_calls_under_other_policies(
        self, leased: tuple[usagegate.Client, Bench], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ug, _ = leased

        def full(_self: Spool) -> None:
            raise OSError("spool full")

        monkeypatch.setattr(Spool, "_capacity", full)
        with pytest.raises(SpoolUnavailable):
            one_call(ug)


@pytest.mark.anyio
async def test_async_calls_have_the_same_semantics(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    ug = async_client(tmp_path, admission, tags=TEAM, admission_timeout=0.0)
    server = ControlServer()
    bench = attach(ug, server)
    await bench.warm(TEAM)

    async def call(*, cancel: bool = False) -> None:
        async with ug.reserve(manual()) as reservation:
            async for attempt in reservation.attempts():
                async with attempt:
                    if cancel:
                        raise asyncio.CancelledError
            reservation.settle(None)

    await call()
    with pytest.raises(asyncio.CancelledError):
        await call(cancel=True)
    assert admission.requests == []
    bench.manager.close()
    server.policy = "fail_open"
    bench = attach(ug, server)
    await bench.warm(TEAM)
    admission.fail_statuses = [503] * 10
    await call()
    kinds = by_kind(spool_facts(tmp_path / "spool"))
    assert kinds.count("lease_debit") == 2
    assert kinds.count("unenforced_call") == 1
    assert kinds.count("reservation_settled") == 3


def test_options_need_shipping(tmp_path: Path) -> None:
    for option in ("client_leases", "fail_open"):
        settings: dict[str, Any] = {option: True}
        with pytest.raises(ValueError, match="background shipping"):
            usagegate.Client(
                server_url="http://ug", api_key="k", spool_dir=tmp_path, ship=False, **settings
            )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.invariant("S6")
def test_a_forked_child_never_uses_its_parents_leases(
    leased: tuple[usagegate.Client, Bench],
) -> None:
    ug, bench = leased
    read, write = os.pipe()
    child = os.fork()
    if child == 0:  # pragma: no cover - runs in the child
        try:
            spool = ug.runtime.spool
            inherited = ug.runtime.leases is bench.manager
            os.write(write, b"bad" if inherited or spool is bench.manager.spool else b"ok")
        finally:
            os._exit(0)
    os.waitpid(child, 0)
    assert os.read(read, 8) == b"ok"
    assert bench.manager.claim(TEAM, BOUND, VERIFIED) is not None


class TestEphemeralSpool:
    """D20: without a durable dispatch intent only acknowledged unbounded exposure is allowed."""

    def ephemeral(
        self, tmp_path: Path, admission: FakeAdmission, policy: str | None
    ) -> usagegate.Client:
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/failure-policy":
                if policy is None:
                    raise httpx.ConnectError("down")
                return httpx.Response(
                    200, json={"policy": policy, "suspended": False, "selector_keys": []}
                )
            status, body = admission.decide(request.url.path, json.loads(request.content))
            return httpx.Response(status, json=body)

        return usagegate.Client(
            server_url="http://127.0.0.1:9",
            api_key="k",
            spool_dir=tmp_path / "spool",
            admission_timeout=0.05,
            fail_open=True,
            ephemeral=True,
            http=httpx.Client(base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handle)),
        )

    def test_a_fail_open_budget_may_use_one(self, tmp_path: Path, admission: FakeAdmission) -> None:
        with self.ephemeral(tmp_path, admission, "fail_open") as ug:
            for _ in range(2):
                one_call(ug)
        assert len(admission.admissions) == 2

    @pytest.mark.parametrize("policy", ["fail_closed", "client_lease"])
    def test_other_budgets_are_refused_before_admission(
        self, tmp_path: Path, admission: FakeAdmission, policy: str
    ) -> None:
        with (
            self.ephemeral(tmp_path, admission, policy) as ug,
            pytest.raises(SpoolUnavailable, match=policy),
        ):
            one_call(ug).open()
        assert admission.admissions == {}

    def test_an_unknown_policy_fails_closed(self, tmp_path: Path, admission: FakeAdmission) -> None:
        with (
            self.ephemeral(tmp_path, admission, None) as ug,
            pytest.raises(EnforcementUnavailable, match="fail_closed"),
        ):
            one_call(ug).open()

    def test_memory_filesystems_must_be_declared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("usagegate.shipping.volatile_filesystem", lambda _path: "tmpfs")
        ug = usagegate.Client(
            server_url="http://127.0.0.1:9", api_key="k", spool_dir=tmp_path, ship=False
        )
        with pytest.raises(SpoolUnavailable, match="tmpfs"):
            one_call(ug).open()

    def test_it_excludes_durable_options(self, tmp_path: Path) -> None:
        for fail_open, client_leases in ((False, False), (True, True)):
            with pytest.raises(ValueError, match="ephemeral"):
                usagegate.Client(
                    server_url="http://127.0.0.1:9",
                    api_key="k",
                    spool_dir=tmp_path,
                    ephemeral=True,
                    fail_open=fail_open,
                    client_leases=client_leases,
                )
