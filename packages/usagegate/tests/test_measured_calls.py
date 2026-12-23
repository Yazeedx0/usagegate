import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sdk_harness import (
    FakeAdmission,
    admission_fixture,  # noqa: F401 - pytest fixture
    by_kind,
    client,
    manual,
    spool_facts,
)
from test_lifecycle import CHAT, MESSAGES, ant, oai
from testing.fake_provider import FakeProvider, Step

import usagegate
from usagegate.leases import LeaseManager
from usagegate_core.admission import AdmissionResult, BoundQuality, Decision, new_reservation_id
from usagegate_core.bounds import CostEnvelope
from usagegate_core.client_leases import LeaseSecret
from usagegate_core.events import AttemptOutcome, FactKind
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.spool import Spool

# Calls whose bound and charge the server computes: what leaves the process, what happens with a
# server that cannot do it, and admission from leases with the server's rates.

SECRETS = ("PROMPT-7f3a", "SYSTEM-7f3a", "TOOL-7f3a", "ARGUMENT-7f3a", "RESULT-7f3a", "sk-7f3a")
PRIVATE: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "max_tokens": 32,
    "user": "PROMPT-7f3a@example.com",
    "metadata": {"note": "PROMPT-7f3a"},
    "messages": [
        {"role": "system", "content": "SYSTEM-7f3a"},
        {"role": "user", "content": "PROMPT-7f3a"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "TOOL-7f3a", "arguments": '{"a": "ARGUMENT-7f3a"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "RESULT-7f3a"},
    ],
    "tools": [{"type": "function", "function": {"name": "TOOL-7f3a", "parameters": {}}}],
    "extra_headers": {"X-Customer": "sk-7f3a"},
}


def test_no_content_leaves_the_process(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        ug.openai.chat(oai(fake), **PRIVATE)
        list(ug.openai.chat_stream(oai(fake), **PRIVATE))
        sent = json.dumps(admission.bodies)
        written = b"".join(p.read_bytes() for p in (tmp_path / "spool").rglob("*") if p.is_file())
    assert len(fake.seen) == 2
    for secret in SECRETS:
        assert secret not in sent
        assert secret.encode() not in written
    assert set(admission.bodies[0]) == {
        "reservation_id", "logical_call_id", "tags", "lease_seconds", "provider", "api", "model",
        "measurements",
    }  # fmt: skip


def test_usage_is_reported_as_the_provider_gave_it(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    with client(tmp_path, admission) as ug:
        ug.openai.chat(oai(FakeProvider()), **CHAT)
        ug.anthropic.messages(ant(FakeProvider()), **MESSAGES)
        written = spool_facts(tmp_path / "spool", as_written=True)
    finished = [f for f in written if f.kind is FactKind.ATTEMPT_FINISHED]
    assert [f.outcome for f in finished] == [AttemptOutcome.REPORTED] * 2
    for fact in finished:
        assert fact.usage is None
        assert fact.report is not None
        assert fact.report.sdk.startswith("usagegate-python ")
        assert fact.report.report.usage is not None
    assert by_kind(spool_facts(tmp_path / "spool")).count("attempt_finished:exact") == 2


def test_the_server_decides_the_amount(tmp_path: Path, admission: FakeAdmission) -> None:
    """The hold, top-ups and refusals use the server's bound, not one computed here."""
    bounded = admission._bounded

    def dearer(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, answer = bounded(body)
        return status, {**answer, "bound_nano": 7_000_000}

    admission._bounded = dearer  # type: ignore[method-assign]
    fake = FakeProvider([Step(status=500), Step()])
    with client(tmp_path, admission, sleep=lambda _s: None) as ug:
        ug.openai.chat(oai(fake), **CHAT)
        assert ug.fetch_quote("openai", "chat.completions", CHAT).hold_nano == 7_000_000
        admission.deny_all = True
        with pytest.raises(usagegate.BudgetExceeded) as denied:
            ug.openai.chat(oai(fake), **CHAT)
    assert admission.held_nano == 14_000_000  # one admission and the top-up of its retry
    assert denied.value.requested_nano == 7_000_000


# ------------------------------------------------------------------------------ older servers


def test_an_older_server_is_refused_before_dispatch(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    admission.old_server = True
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        with pytest.raises(usagegate.IncompatibleServer, match="Upgrade the server"):
            ug.openai.chat(oai(fake), **CHAT)
        with pytest.raises(usagegate.IncompatibleServer):
            ug.fetch_quote("openai", "chat.completions", CHAT)
    assert fake.seen == []
    assert by_kind(spool_facts(tmp_path / "spool")) == ["reservation_abandoned"]


def test_an_older_server_gets_facts_it_can_read(tmp_path: Path, admission: FakeAdmission) -> None:
    """With the caller's own bound nothing depends on the new contracts."""
    admission.old_server = True
    with client(tmp_path, admission) as ug:
        ug.openai.chat(oai(FakeProvider()), bound=manual(5_000_000), **CHAT)
        written = spool_facts(tmp_path / "spool", as_written=True)
    assert [f.version for f in written] == [1, 1, 1]
    assert by_kind(written)[1] == "attempt_finished:exact"
    assert written[1].usage is not None


@pytest.mark.parametrize("body", [{"error": {"code": "invalid_request", "message": "no"}}, "no"])
def test_other_refusals_keep_their_meaning(tmp_path: Path, body: object) -> None:
    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json=body, headers={"UsageGate-Contracts": "measurement=1"})

    http = httpx.Client(base_url="http://ug", transport=httpx.MockTransport(answer))
    fake = FakeProvider()
    with (
        usagegate.Client(
            server_url="http://ug", api_key="k", spool_dir=tmp_path / "s", ship=False, http=http
        ) as ug,
        pytest.raises(usagegate.AdmissionRejected) as refused,
    ):
        ug.openai.chat(oai(fake), **CHAT)
    assert not isinstance(refused.value, usagegate.UnboundedRequest)
    assert fake.seen == []


# ------------------------------------------------------------------------- the server's rates


class Clock:
    now = 1_000_000_000_000

    def __call__(self) -> int:
        return self.now


def _measured(content: str = "hi") -> RequestMeasurement:
    request = {**CHAT, "messages": [{"role": "user", "content": content}]}
    call = usagegate.bounds.measure("openai", "chat.completions", request, strict=False)
    return call.measurements[0]


def _answer(admission: FakeAdmission, measurement: RequestMeasurement, **fields: Any) -> Any:
    body = {"provider": "openai", "api": "chat.completions", "model": measurement.model}
    _, data = admission._bounded(
        {**body, "measurements": [measurement.to_json_dict()], "envelope": True}
    )
    values: dict[str, Any] = {
        "envelope": CostEnvelope.from_json_dict(data["rates"]["envelope"]),
        "prices": "1.0",
        "envelope_lifetime_ms": 60_000,
        **fields,
    }
    return data["bound_nano"], AdmissionResult(
        reservation_id=new_reservation_id(),
        decision=Decision.ADMITTED,
        state="HELD",
        hold_nano=data["bound_nano"],
        deadline=None,
        **values,
    )


@pytest.fixture(name="manager")
def manager_fixture(tmp_path: Path) -> Iterator[LeaseManager]:
    spool = Spool.create(tmp_path / "leases")
    yield LeaseManager(spool, client_leases=True, fail_open=False, clock=Clock())
    spool.close()


def test_rates_bound_every_request_of_their_class(
    manager: LeaseManager, admission: FakeAdmission
) -> None:
    small, large = _measured(), _measured("hello " * 200)
    assert manager.bound(small) is None
    _, answer = _answer(admission, small)
    manager.learn_rates(answer, manager.now_ns())
    for measurement in (small, large):
        expected, _ = _answer(admission, measurement)
        found = manager.bound(measurement)
        assert found is not None
        assert found[0].hold_nano == expected
        assert found[1] == answer.envelope.envelope_id
    other = usagegate.bounds.measure(
        "openai", "chat.completions", {**CHAT, "service_tier": "priority"}, strict=False
    )
    assert manager.bound(other.measurements[0]) is None  # another class: other prices apply


def test_rates_end_with_their_lifetime(manager: LeaseManager, admission: FakeAdmission) -> None:
    clock = manager._clock
    assert isinstance(clock, Clock)
    _, answer = _answer(admission, _measured(), envelope_lifetime_ms=1_000)
    manager.learn_rates(answer, clock.now)
    clock.now += 999_999_999
    assert manager.bound(_measured()) is not None
    clock.now += 1
    assert manager.bound(_measured()) is None


def test_other_prices_replace_all_rates(manager: LeaseManager, admission: FakeAdmission) -> None:
    clock = manager._clock
    assert isinstance(clock, Clock)
    _, answer = _answer(admission, _measured())
    manager.learn_rates(answer, clock.now)
    policy = {"policy": "client_lease", "suspended": False, "selector_keys": []}
    manager.learned({}, {**policy, "prices": "1.0"})
    assert manager.bound(_measured()) is not None
    asked_before_the_change = clock.now
    clock.now += 1_000
    manager.learned({}, {**policy, "prices": "2.0"})
    assert manager.bound(_measured()) is None
    manager.learn_rates(answer, asked_before_the_change)  # arrives late, with the old prices
    assert manager.bound(_measured()) is None


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: e.update(v=2),
        lambda e: e["segments"][0]["rates"][0].update(input=1),
        lambda e: e.pop("scale"),
    ],
)
def test_unusable_rates_keep_admission_online(
    damage: Callable[[dict[str, Any]], None], tmp_path: Path, admission: FakeAdmission
) -> None:
    bounded = admission._bounded

    def damaged(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, answer = bounded(body)
        damage(answer["rates"]["envelope"])
        return status, answer

    admission._bounded = damaged  # type: ignore[method-assign]
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        spool = ug.runtime.spool
        ug.runtime._leases = LeaseManager(spool, client_leases=True, fail_open=False)
        ug.openai.chat(oai(fake), **CHAT)
        ug.openai.chat(oai(fake), **CHAT)
    assert admission.requests == ["/v1/admissions"] * 2
    assert len(fake.seen) == 2


def test_a_lease_covers_the_second_call(tmp_path: Path, admission: FakeAdmission) -> None:
    """The first call of a class brings the rates. The next one needs no request at all, and its
    debit says what the bound was computed from."""
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        spool = ug.runtime.spool
        manager = LeaseManager(spool, client_leases=True, fail_open=False)
        ug.runtime._leases = manager
        policy = {"policy": "client_lease", "suspended": False, "selector_keys": []}
        manager.learned({}, {**policy, "prices": "0.0-test"})
        lease = new_reservation_id()
        spool.open_lease(lease, LeaseSecret.new().return_key)
        spool.activate_lease(lease, 10**9)
        ug.openai.chat(oai(fake), **CHAT)
        assert admission.bodies[0]["envelope"] is True
        hold = admission.held_nano
        _grant(manager, lease, 10**9)
        ug.openai.chat(oai(fake), **CHAT)
        with pytest.raises(usagegate.UnboundedRequest):  # strict: only the server may answer
            ug.openai.chat(oai(fake), strict=True, **CHAT)
    assert admission.requests == ["/v1/admissions"] * 2
    assert len(fake.seen) == 2
    debit = next(f for f in spool_facts(tmp_path / "spool") if f.kind is FactKind.LEASE_DEBIT)
    assert debit.call is not None
    assert debit.call.bound_nano == hold
    assert debit.call.measurement is not None
    assert debit.call.envelope_id is not None
    assert debit.version == 2


def _grant(manager: LeaseManager, lease_id: Any, amount: int) -> None:
    from usagegate.leases import _Lease  # noqa: PLC0415 - as if the server had granted it

    (scope,) = manager._scopes.values()
    now = manager.now_ns()
    hour = int(timedelta(hours=1).total_seconds()) * 10**9
    scope.leases.append(
        _Lease(
            lease_id=lease_id,
            secret=LeaseSecret.new(),
            amount_nano=amount,
            remaining_nano=amount,
            strict=False,
            renew_ns=now + hour,
            expires_ns=now + hour,
        )
    )


def test_quality_of_rates_reaches_the_lease(
    manager: LeaseManager, admission: FakeAdmission
) -> None:
    _, answer = _answer(admission, _measured())
    manager.learn_rates(answer, manager.now_ns())
    found = manager.bound(_measured())
    assert found is not None
    assert found[0].quality is not BoundQuality.VERIFIED
    assert found[0].reasons
