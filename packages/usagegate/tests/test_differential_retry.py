import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import formatdate
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import openai
import pytest
from sdk_harness import (
    FakeAdmission,
    admission_fixture,  # noqa: F401 - pytest fixtures
    async_client,
    by_kind,
    client,
    no_sleep,
    spool_facts,
)
from testing.fake_provider import FakeProvider, Step

# Differential retry tests (SDK_DESIGN §5): the same
# scripted provider behaviour is driven once through the real SDK with its own retries and
# once through a UsageGate guarded call (SDK retries disabled, UsageGate-owned retries).
# Both must make the same requests, send the same retry-count headers, wait the same delays
# (jitter pinned) and end with the same outcome. Runs offline against the fake provider.

JITTER = 0.37
PAST = formatdate(0, usegmt=True)


@dataclass(frozen=True)
class Trace:
    requests: int
    retry_headers: tuple[str | None, ...]
    sleeps: tuple[float, ...]
    outcome: str


SCENARIOS: dict[str, list[Step]] = {
    "500-500-ok": [Step(status=500), Step(status=500), Step()],
    "exhausted": [Step(status=500)] * 4,
    "400-no-retry": [Step(status=400)],
    "404-no-retry": [Step(status=404)],
    "408": [Step(status=408), Step()],
    "409": [Step(status=409), Step()],
    "429-retry-after": [Step(status=429, headers={"retry-after": "3"}), Step()],
    "429-retry-after-float": [Step(status=429, headers={"retry-after": "1.5"}), Step()],
    "retry-after-ms": [Step(status=503, headers={"retry-after-ms": "1500"}), Step()],
    "retry-after-zero": [Step(status=503, headers={"retry-after": "0"}), Step()],
    "retry-after-past-date": [Step(status=503, headers={"retry-after": PAST}), Step()],
    "retry-after-huge": [Step(status=429, headers={"retry-after": "500"}), Step()],
    "retry-after-garbage": [Step(status=429, headers={"retry-after": "soon"}), Step()],
    "should-retry-false": [Step(status=500, headers={"x-should-retry": "false"})],
    "should-retry-true-400": [Step(status=400, headers={"x-should-retry": "true"}), Step()],
    "connect-error": [Step(connect_error=True), Step()],
    "connect-exhausted": [Step(connect_error=True)] * 4,
}


def _openai(fake: FakeProvider, max_retries: int, *, aio: bool = False) -> Any:
    if aio:
        return openai.AsyncOpenAI(
            api_key="k",
            base_url="http://fake/v1",
            max_retries=max_retries,
            http_client=httpx2.AsyncClient(transport=fake.async_transport(httpx2)),
        )
    return openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        max_retries=max_retries,
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )


def _anthropic(fake: FakeProvider, max_retries: int, *, aio: bool = False) -> Any:
    if aio:
        return anthropic.AsyncAnthropic(
            api_key="k",
            base_url="http://fake",
            max_retries=max_retries,
            http_client=httpx2.AsyncClient(transport=fake.async_transport(httpx2)),
        )
    return anthropic.Anthropic(
        api_key="k",
        base_url="http://fake",
        max_retries=max_retries,
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )


PROVIDERS: dict[str, tuple[Callable[..., Any], str, dict[str, Any]]] = {
    "openai": (
        _openai,
        "chat",
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16},
    ),
    "anthropic": (
        _anthropic,
        "messages",
        {
            "model": "claude-3-5-haiku-latest",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "hi"}],
        },
    ),
}


def _native_call(provider: str, sdk: Any, kwargs: dict[str, Any]) -> Any:
    if provider == "openai":
        return sdk.chat.completions.create(**kwargs)
    return sdk.messages.create(**kwargs)


def _outcome(error: BaseException | None) -> str:
    if error is None:
        return "ok"
    status = getattr(error, "status_code", None)
    return f"{type(error).__name__}:{status}"


def _trace(fake: FakeProvider, sleeps: list[float], error: BaseException | None) -> Trace:
    header = "x-stainless-retry-count"
    return Trace(
        requests=len(fake.seen),
        retry_headers=tuple(s.headers.get(header) for s in fake.seen),
        sleeps=tuple(round(s, 9) for s in sleeps),
        outcome=_outcome(error),
    )


def _run_native(provider: str, steps: list[Step], monkeypatch: pytest.MonkeyPatch) -> Trace:
    factory, _, kwargs = PROVIDERS[provider]
    module = openai if provider == "openai" else anthropic
    fake = FakeProvider(steps)
    sleeps: list[float] = []
    monkeypatch.setattr(module._base_client.time, "sleep", sleeps.append)
    monkeypatch.setattr(module._base_client, "random", lambda: JITTER)
    error: BaseException | None = None
    try:
        _native_call(provider, factory(fake, 3), kwargs)
    except Exception as caught:  # noqa: BLE001 - the outcome is what is compared
        error = caught
    monkeypatch.undo()
    return _trace(fake, sleeps, error)


def _run_guarded(provider: str, steps: list[Step], tmp: Path, admission: FakeAdmission) -> Trace:
    factory, method, kwargs = PROVIDERS[provider]
    fake = FakeProvider(steps)
    sleeps: list[float] = []
    ug = client(tmp, admission, sleep=sleeps.append, jitter=lambda: JITTER)
    error: BaseException | None = None
    try:
        getattr(getattr(ug, provider), method)(factory(fake, 3), **kwargs)
    except Exception as caught:  # noqa: BLE001
        error = caught
    finally:
        ug.close()
    return _trace(fake, sleeps, error)


@pytest.mark.invariant("R7")
@pytest.mark.parametrize("provider", sorted(PROVIDERS))
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_sync_guarded_retries_match_the_sdk(
    provider: str,
    scenario: str,
    tmp_path: Path,
    admission: FakeAdmission,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = _run_native(provider, SCENARIOS[scenario], monkeypatch)
    guarded = _run_guarded(provider, SCENARIOS[scenario], tmp_path, admission)
    assert guarded == native


@pytest.mark.invariant("R7")
@pytest.mark.parametrize("provider", sorted(PROVIDERS))
@pytest.mark.parametrize(
    "scenario", ["500-500-ok", "429-retry-after", "connect-error", "exhausted"]
)
def test_async_guarded_retries_match_the_sdk(
    provider: str,
    scenario: str,
    tmp_path: Path,
    admission: FakeAdmission,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, method, kwargs = PROVIDERS[provider]
    module = openai if provider == "openai" else anthropic
    steps = SCENARIOS[scenario]

    native_fake = FakeProvider(steps)
    native_sleeps: list[float] = []

    async def record(seconds: float) -> None:
        native_sleeps.append(seconds)

    monkeypatch.setattr(module._base_client.anyio, "sleep", record)
    monkeypatch.setattr(module._base_client, "random", lambda: JITTER)
    native_error: BaseException | None = None
    sdk = factory(native_fake, 3, aio=True)

    async def native() -> None:
        if provider == "openai":
            await sdk.chat.completions.create(**kwargs)
        else:
            await sdk.messages.create(**kwargs)

    try:
        asyncio.run(native())
    except Exception as caught:  # noqa: BLE001
        native_error = caught
    monkeypatch.undo()

    guarded_fake = FakeProvider(steps)
    guarded_sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        guarded_sleeps.append(seconds)

    guarded_error: BaseException | None = None

    async def guarded() -> None:
        ug = async_client(tmp_path, admission, sleep=sleep, jitter=lambda: JITTER)
        try:
            await getattr(getattr(ug, provider), method)(
                factory(guarded_fake, 3, aio=True), **kwargs
            )
        finally:
            await ug.aclose()

    try:
        asyncio.run(guarded())
    except Exception as caught:  # noqa: BLE001
        guarded_error = caught
    assert _trace(guarded_fake, guarded_sleeps, guarded_error) == _trace(
        native_fake, native_sleeps, native_error
    )


@pytest.mark.invariant("R7")
@pytest.mark.parametrize("provider", sorted(PROVIDERS))
def test_every_retry_is_its_own_attempt(
    provider: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    """Each request the provider saw has its own durable intent and outcome."""
    factory, method, kwargs = PROVIDERS[provider]
    fake = FakeProvider(SCENARIOS["500-500-ok"])
    ug = client(tmp_path, admission, sleep=no_sleep())
    getattr(getattr(ug, provider), method)(factory(fake, 3), **kwargs)
    ug.close()
    kinds = by_kind(spool_facts(tmp_path / "spool"))
    assert kinds == [
        "attempt_intent",
        "attempt_finished:uncertain",
        "attempt_intent",
        "attempt_finished:uncertain",
        "attempt_intent",
        "attempt_finished:exact",
        "reservation_settled",
    ]
    assert len(fake.seen) == 3
