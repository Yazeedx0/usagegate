import asyncio
import os
import stat
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import openai
import pytest
from sdk_harness import (  # noqa: F401 - pytest fixtures
    FakeAdmission,
    admission_fixture,
    anyio_backend_fixture,
    async_client,
    by_kind,
    client,
    manual,
    no_sleep,
    spool_facts,
)
from testing.fake_provider import FakeProvider, Step

import usagegate
from usagegate.admission import _delay
from usagegate.outcomes import inspect_exception
from usagegate_core.bounds import builtin_profiles
from usagegate_core.events import AttemptOutcome, FactKind
from usagegate_core.nonbillable import NonBillableEntry, NonBillableRegistry

CHAT: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 16,
}
MESSAGES: dict[str, Any] = {
    "model": "claude-3-5-haiku-latest",
    "max_tokens": 16,
    "messages": [{"role": "user", "content": "hi"}],
}


def oai(fake: FakeProvider, **kwargs: Any) -> openai.OpenAI:
    return openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
        **kwargs,
    )


def aoai(fake: FakeProvider) -> openai.AsyncOpenAI:
    return openai.AsyncOpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.AsyncClient(transport=fake.async_transport(httpx2)),
    )


def ant(fake: FakeProvider) -> anthropic.Anthropic:
    return anthropic.Anthropic(
        api_key="k",
        base_url="http://fake",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )


def facts(tmp: Path) -> list[str]:
    return by_kind(spool_facts(tmp / "spool"))


# ----------------------------------------------------------------------------- admission


@pytest.mark.invariant("R7")
def test_successful_call_records_intent_before_dispatch_and_settles(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission, tags={"team": "search"}) as ug:
        reply = ug.openai.chat(oai(fake), tags={"user": "u1"}, **CHAT)
    assert isinstance(reply, openai.types.chat.ChatCompletion)  # native type preserved
    recorded = spool_facts(tmp_path / "spool")
    assert by_kind(recorded) == ["attempt_intent", "attempt_finished:exact", "reservation_settled"]
    settled = recorded[-1]
    assert dict(settled.tags or ()) == {"team": "search", "user": "u1"}
    assert settled.attempts == 1
    assert recorded[1].usage is not None
    assert recorded[1].usage.provider == "openai"
    assert len(admission.admissions) == 1


def test_denied_admission_never_dispatches(tmp_path: Path, admission: FakeAdmission) -> None:
    admission.deny_all = True
    fake = FakeProvider()
    with client(tmp_path, admission) as ug, pytest.raises(usagegate.BudgetExceeded) as caught:
        ug.openai.chat(oai(fake), **CHAT)
    assert caught.value.requested_nano > 0
    assert fake.seen == []
    assert facts(tmp_path) == ["reservation_abandoned"]


def test_unreachable_admission_fails_closed(tmp_path: Path, admission: FakeAdmission) -> None:
    admission.fail_statuses = [503] * 1000
    fake = FakeProvider()
    with (
        client(tmp_path, admission, admission_timeout=0.2) as ug,
        pytest.raises(usagegate.EnforcementUnavailable),
    ):
        ug.openai.chat(oai(fake), **CHAT)
    assert fake.seen == []
    # The admission may have committed: the reservation is abandoned, never left unbounded.
    assert facts(tmp_path) == ["reservation_abandoned"]


def test_admission_retries_are_spread_and_never_earlier_than_the_server_asked() -> None:
    backoff = {_delay(10, None) for _ in range(50)}
    assert len(backoff) > 1
    assert all(0.5 <= delay <= 1 for delay in backoff)
    hinted = {_delay(0, httpx.Response(503, headers={"retry-after": "1"})) for _ in range(50)}
    assert len(hinted) > 1
    assert all(1 <= delay <= 1.25 for delay in hinted)


def test_transient_admission_errors_are_resent_with_the_same_identity(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    admission.fail_statuses = [503, 502]
    with client(tmp_path, admission) as ug:
        ug.openai.chat(oai(FakeProvider()), **CHAT)
    assert admission.requests == ["/v1/admissions"] * 3
    assert len(admission.admissions) == 1


def test_rejected_admission_request_is_not_retried(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    admission.fail_statuses = [403]
    fake = FakeProvider()
    with client(tmp_path, admission) as ug, pytest.raises(usagegate.AdmissionRejected):
        ug.openai.chat(oai(fake), **CHAT)
    assert fake.seen == []
    assert facts(tmp_path) == ["reservation_abandoned"]


# ----------------------------------------------------------------------------- bounds


@pytest.mark.invariant("S7")
def test_strict_requires_verified_bounds(tmp_path: Path, admission: FakeAdmission) -> None:
    """No shipped profile is VERIFIED (gate G3), so a strict call is refused by admission: nothing
    is reserved and nothing is dispatched."""
    fake = FakeProvider()
    with client(tmp_path, admission, strict=True) as ug:
        with pytest.raises(usagegate.UnboundedRequest) as refused:
            ug.openai.chat(oai(fake), **CHAT)
        assert any("provisional" in reason for reason in refused.value.reasons)
        with pytest.raises(usagegate.UnboundedRequest):
            ug.anthropic.messages(ant(fake), strict=True, **MESSAGES)
    assert fake.seen == []
    assert admission.requests == ["/v1/admissions"] * 2
    assert admission.admissions == {}
    assert facts(tmp_path) == ["reservation_abandoned"] * 2


def test_own_profiles_are_applied_before_admission(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    """The server does not know what a client with its own catalog or profiles goes by, so this
    client refuses by itself and sends the bound."""
    fake = FakeProvider()
    with client(tmp_path, admission, profiles=builtin_profiles()) as ug:
        with pytest.raises(usagegate.UnboundedRequest):
            ug.openai.chat(oai(fake), strict=True, **CHAT)
        assert admission.requests == []
        ug.openai.chat(oai(fake), **CHAT)
        bound = ug.quote("openai", "chat.completions", CHAT)
    assert admission.bodies[0]["bound_nano"] == bound.hold_nano
    assert "measurements" not in admission.bodies[0]


def test_unbounded_request_is_refused(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    request = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
    with client(tmp_path, admission) as ug:
        bound = ug.quote("openai", "chat.completions", request)
        assert bound.hold_nano > 0  # model maximum output applies
        with pytest.raises(usagegate.UnboundedRequest):
            ug.openai.chat(oai(fake), model="no-such-model", messages=request["messages"])
    assert fake.seen == []


def test_unpriced_provider_needs_an_explicit_bound(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        vllm = ug.provider("vllm")
        with pytest.raises(usagegate.UnboundedRequest):
            vllm.chat(oai(fake), model="llama", messages=CHAT["messages"], max_tokens=8)
        bound = manual(5_000_000, provider="vllm")
        vllm.chat(oai(fake), bound=bound, model="llama", messages=CHAT["messages"], max_tokens=8)
        with pytest.raises(usagegate.UsageError):
            ug.openai.chat(oai(fake), bound=bound, **CHAT)
    recorded = spool_facts(tmp_path / "spool")
    usage = next(f.usage for f in recorded if f.usage is not None)
    assert usage.provider == "vllm"
    assert admission.admissions[next(iter(admission.admissions))]["hold_nano"] == 5_000_000


def test_registry_provider_uses_its_own_catalog(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        bound = ug.quote("groq", "chat.completions", {**CHAT, "model": "llama-3.3-70b-versatile"})
        assert bound.quality.value in {"provisional", "partial"}  # never verified when derived
        assert any("groq~openai" in reason for reason in bound.reasons)
        ug.provider("groq").chat(oai(fake), **{**CHAT, "model": "llama-3.3-70b-versatile"})
        with pytest.raises(usagegate.UsageError):
            ug.provider("no-such-provider")
    recorded = spool_facts(tmp_path / "spool")
    assert recorded[1].outcome is AttemptOutcome.EXACT
    assert recorded[1].usage is not None
    assert recorded[1].usage.provider == "groq"


def test_custom_provider_registration_is_per_client(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    with client(tmp_path, admission) as ug, client(tmp_path / "b", admission) as other:
        ug.register_provider("acme-llm", protocol="openai", base_url="https://llm.acme.test/v1")
        assert ug.capability("acme-llm", "chat.completions").strict_eligible is False
        with pytest.raises(usagegate.UsageError):
            other.capability("acme-llm", "chat.completions")
        with pytest.raises(ValueError, match="already registered"):
            ug.register_provider("acme-llm")
        with pytest.raises(ValueError, match="no guarded binding"):
            ug.register_provider("acme2", protocol="openai", apis=("messages",))


# ----------------------------------------------------------------------------- outcomes


@pytest.mark.invariant("R7")
def test_missing_usage_is_uncertain_never_zero(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(omit_usage=True)])
    with client(tmp_path, admission) as ug:
        ug.openai.chat(oai(fake), **CHAT)
    recorded = spool_facts(tmp_path / "spool")
    finished = next(f for f in recorded if f.kind is FactKind.ATTEMPT_FINISHED)
    assert finished.outcome is AttemptOutcome.UNCERTAIN


def test_connect_failure_is_not_dispatched(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(connect_error=True)] * 4)
    with (
        client(tmp_path, admission, sleep=no_sleep()) as ug,
        pytest.raises(openai.APIConnectionError),
    ):
        ug.openai.chat(oai(fake, max_retries=1), **CHAT)
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:not_dispatched",
        "attempt_intent",
        "attempt_finished:not_dispatched",
        "reservation_settled",
    ]


def test_provider_error_response_is_uncertain_without_registry_evidence(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider([Step(status=400, error_type="invalid_request_error")])
    with client(tmp_path, admission) as ug, pytest.raises(openai.BadRequestError):
        ug.openai.chat(oai(fake), **CHAT)
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "reservation_settled",
    ]


@pytest.mark.invariant("S7")
def test_registered_non_billable_response_is_claimed_with_its_evidence(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    now = datetime.now(UTC)
    registry = NonBillableRegistry(
        (
            NonBillableEntry(
                provider="openai",
                api="chat.completions",
                http_status=400,
                error_type="invalid_request_error",
                experiment_ids=("x1-test",),
                verified_at=now - timedelta(days=1),
                expires_at=now + timedelta(days=30),
            ),
        )
    )
    fake = FakeProvider([Step(status=400, error_type="invalid_request_error")])
    with (
        client(tmp_path, admission, non_billable=registry) as ug,
        pytest.raises(openai.BadRequestError),
    ):
        ug.openai.chat(oai(fake), **CHAT)
    recorded = spool_facts(tmp_path / "spool")
    finished = next(f for f in recorded if f.kind is FactKind.ATTEMPT_FINISHED)
    assert finished.outcome is AttemptOutcome.REJECTED_UNBILLED
    assert finished.http_status == 400
    assert finished.error_class == "invalid_request_error"


@pytest.mark.invariant("I5")
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_sdks_send_no_idempotency_key_and_duplicate_billing_is_recorded(
    provider: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    """I5: the provider bills a request that then fails; the retry is billed again.

    Neither SDK sends an idempotency header (verified against the real SDK on the wire), so
    UsageGate cannot prevent the double charge: it records both attempts as potentially
    billable (uncertain + exact) and never as one.
    """
    fake = FakeProvider([Step(status=500, bill=True), Step()])
    with client(tmp_path, admission, sleep=no_sleep()) as ug:
        if provider == "openai":
            ug.openai.chat(oai(fake), **CHAT)
        else:
            ug.anthropic.messages(ant(fake), **MESSAGES)
    for seen in fake.seen:
        assert not {n for n in seen.header_names if "idempotency" in n}
    assert [b.billed for b in fake.billing] == [True, True]
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "attempt_intent",
        "attempt_finished:exact",
        "reservation_settled",
    ]


@pytest.mark.invariant("R7")
def test_retries_top_up_the_reservation(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(status=500), Step(status=500), Step()])
    with client(tmp_path, admission, sleep=no_sleep()) as ug:
        ug.openai.chat(oai(fake), **CHAT)
    paths = admission.requests
    assert paths[0] == "/v1/admissions"
    assert sum(p.endswith("/topups") for p in paths) == 2
    rid = next(iter(admission.admissions))
    bound = admission.admissions[rid]["hold_nano"] // 3
    assert admission.held_nano == 3 * bound


@pytest.mark.invariant("R7")
def test_denied_top_up_stops_retrying_and_settles(tmp_path: Path, admission: FakeAdmission) -> None:
    probe = FakeAdmission()
    with client(tmp_path / "probe", probe) as ug:
        bound = ug.quote("openai", "chat.completions", CHAT).hold_nano
    admission.limit_nano = bound  # room for exactly one attempt
    fake = FakeProvider([Step(status=500), Step()])
    with (
        client(tmp_path, admission, sleep=no_sleep()) as ug,
        pytest.raises(usagegate.BudgetExceeded),
    ):
        ug.openai.chat(oai(fake), **CHAT)
    assert len(fake.seen) == 1
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "reservation_settled",
    ]


def test_spool_failure_blocks_dispatch(tmp_path: Path, admission: FakeAdmission) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(stat.S_IRUSR | stat.S_IXUSR)
    fake = FakeProvider()
    try:
        with client(tmp_path, admission) as ug, pytest.raises(usagegate.SpoolUnavailable):
            ug.openai.chat(oai(fake), **CHAT)
    finally:
        spool.chmod(stat.S_IRWXU)
    assert fake.seen == []
    assert admission.requests == []


# ----------------------------------------------------------------------------- streams


def test_stream_exhaustion_settles_exactly(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        stream = ug.openai.chat_stream(oai(fake), **CHAT)
        events = list(stream)
    assert len(events) == 7
    assert stream.usage is not None
    assert stream.usage.status.value == "complete"
    assert facts(tmp_path) == ["attempt_intent", "attempt_finished:exact", "reservation_settled"]
    request = fake.seen[0]
    assert request.path.endswith("/chat/completions")


def test_interrupted_stream_is_uncertain(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(cut_after=3)])
    with client(tmp_path, admission) as ug:
        stream = ug.anthropic.messages_stream(ant(fake), **MESSAGES)
        with pytest.raises(anthropic.APIConnectionError):
            for _ in stream:
                pass
    kinds = facts(tmp_path)
    assert kinds[-1] == "reservation_settled"
    assert kinds[1] in {"attempt_finished:lower_bound", "attempt_finished:uncertain"}
    assert len(fake.seen) == 1  # failures after the first event are never retried


def test_failure_before_first_event_is_retried(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(status=503), Step()])
    with (
        client(tmp_path, admission, sleep=no_sleep()) as ug,
        ug.openai.chat_stream(oai(fake), **CHAT) as stream,
    ):
        for _ in stream:
            pass
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "attempt_intent",
        "attempt_finished:exact",
        "reservation_settled",
    ]


def test_early_close_settles_without_claiming_exact(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider([Step(output_tokens=10)])
    with client(tmp_path, admission) as ug:
        with ug.openai.chat_stream(oai(fake), **CHAT) as stream:
            next(stream)
        kinds = facts(tmp_path)
    assert kinds[-1] == "reservation_settled"
    assert kinds[1] != "attempt_finished:exact"


def test_abandoned_stream_is_settled_by_the_garbage_collector(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        stream = ug.openai.chat_stream(oai(fake), **CHAT)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            del stream
        assert any(issubclass(w.category, ResourceWarning) for w in caught)
        assert facts(tmp_path)[-1] == "reservation_settled"


def test_stream_options_include_usage_is_requested(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    captured: list[bytes] = []
    fake = FakeProvider()

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request.read())
        response: httpx2.Response = fake.transport(httpx2).handle_request(request)
        return response

    sdk = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    with client(tmp_path, admission) as ug:
        list(ug.openai.chat_stream(sdk, **CHAT))
    assert b'"include_usage":true' in captured[0].replace(b" ", b"")


# ----------------------------------------------------------------------------- async


@pytest.mark.anyio
async def test_async_call_matches_sync_semantics(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(status=500), Step()])

    async def no_wait(seconds: float) -> None:
        del seconds

    ug = async_client(tmp_path, admission, sleep=no_wait)
    try:
        await ug.openai.chat(aoai(fake), **CHAT)
        stream = await ug.openai.chat_stream(aoai(fake), **CHAT)
        async for _ in stream:
            pass
    finally:
        await ug.aclose()
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "attempt_intent",
        "attempt_finished:exact",
        "reservation_settled",
        "attempt_intent",
        "attempt_finished:exact",
        "reservation_settled",
    ]


@pytest.mark.anyio
async def test_async_flush_never_blocks_the_event_loop(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    """Regression: AsyncClient.flush/aclose polled and joined threads on the event loop."""
    ug = async_client(tmp_path, admission)  # shipping off: flush waits its full timeout
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    try:
        await ug.openai.chat(aoai(FakeProvider()), **CHAT)
        task = asyncio.create_task(ticker())
        assert await ug.flush(0.3) is False  # facts remain: nothing ships them
        task.cancel()
    finally:
        await ug.aclose(0.1)
    assert ticks >= 10  # the loop kept running for the whole wait


@pytest.mark.anyio
async def test_cancellation_during_dispatch_is_recorded_uncertain(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    """A cancelled attempt may already be billed: it is never released as free."""
    fake = FakeProvider([Step(delay=5.0)])
    ug = async_client(tmp_path, admission)
    try:
        task = asyncio.create_task(ug.openai.chat(aoai(fake), **CHAT))
        while not fake.seen:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await ug.aclose()
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "reservation_settled",
    ]


@pytest.mark.anyio
async def test_cancellation_during_admission_abandons(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    admission.fail_statuses = [503] * 1000
    fake = FakeProvider()
    ug = async_client(tmp_path, admission, admission_timeout=30)
    try:
        task = asyncio.create_task(ug.openai.chat(aoai(fake), **CHAT))
        while not admission.requests:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await ug.aclose()
    assert fake.seen == []
    assert facts(tmp_path) == ["reservation_abandoned"]


# ----------------------------------------------------------------------------- core API


def test_core_reserve_api_for_any_call(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(status=429), Step()])
    sdk = oai(fake).with_options(max_retries=0)
    with (
        client(tmp_path, admission, sleep=no_sleep()) as ug,
        ug.reserve(manual(2_000_000)) as reservation,
    ):
        for attempt in reservation.attempts(profile=usagegate.retry.OPENAI, max_retries=2):
            with attempt:
                reply = sdk.chat.completions.create(**CHAT)
        usage = usagegate.integrations.BINDINGS[("openai", "chat.completions")].usage(
            reply,
            usagegate.integrations.Endpoint(
                provider="openai", api="chat.completions", protocol="openai"
            ),
        )
        reservation.settle(usage, http_status=200)
    assert facts(tmp_path) == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "attempt_intent",
        "attempt_finished:exact",
        "reservation_settled",
    ]


def test_reservation_without_attempts_is_abandoned(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    with client(tmp_path, admission) as ug, ug.reserve(manual()):
        pass
    assert facts(tmp_path) == ["reservation_abandoned"]


def test_observer_reports_unmetered_calls_only(tmp_path: Path, admission: FakeAdmission) -> None:
    seen: list[tuple[str, str]] = []
    observer = usagegate.UnmeteredCallObserver(
        hosts={"fake"}, on_unmetered=lambda m, h: seen.append((m, h))
    )
    fake = FakeProvider()
    sdk = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(
            transport=fake.transport(httpx2), event_hooks=observer.event_hooks()
        ),
    )
    with client(tmp_path, admission) as ug:
        ug.openai.chat(sdk, **CHAT)
        assert observer.unmetered == 0
        sdk.chat.completions.create(**CHAT)
    assert observer.unmetered == 1
    assert seen == [("POST", "fake")]


def test_cloud_platform_usage_is_attributed_to_its_own_provider(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    """Regression: Vertex AI usage was recorded as ``google`` (a mismatch → uncertain)."""
    import httpx  # noqa: PLC0415
    from google import genai  # noqa: PLC0415
    from google.genai import types  # noqa: PLC0415

    fake = FakeProvider()
    sdk = genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            base_url="http://fake", client_args={"transport": fake.transport(httpx)}
        ),
    )
    request: dict[str, Any] = {
        "model": "gemini-2.5-flash",
        "contents": "hi",
        "config": {"max_output_tokens": 16, "thinking_config": {"thinking_budget": 0}},
    }
    with client(tmp_path, admission) as ug:
        ug.provider("google-vertex").generate_content(sdk, **request)
        list(ug.provider("google-vertex").generate_content_stream(sdk, **request))
    recorded = [f for f in spool_facts(tmp_path / "spool") if f.kind is FactKind.ATTEMPT_FINISHED]
    assert [f.outcome for f in recorded] == [AttemptOutcome.EXACT, AttemptOutcome.EXACT]
    assert {f.usage.provider for f in recorded if f.usage} == {"google-vertex"}


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ({"type": "invalid_request_error", "code": "x"}, "invalid_request_error"),
        ({"type": "cannot read 'my private text'", "code": "bad_input"}, "bad_input"),
        ({"type": "cannot read 'my private text'"}, "BadRequestError"),
        ({"type": "a" * 65, "code": 7}, "BadRequestError"),
    ],
)
def test_only_identifiers_are_recorded_as_error_types(error: dict[str, Any], expected: str) -> None:
    request = httpx2.Request("POST", "http://provider/v1")
    failure = inspect_exception(
        openai.BadRequestError(
            "bad", response=httpx2.Response(400, request=request), body={"error": error}
        )
    )
    assert (failure.failure.status, failure.error_type) == (400, expected)
