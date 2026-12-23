import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from google import genai
from google.genai import types
from pydantic import BaseModel
from sdk_harness import (
    FakeAdmission,
    admission_fixture,  # noqa: F401 - pytest fixtures
    by_kind,
    client,
    spool_facts,
)
from testing.fake_provider import FakeProvider, Step

import usagegate

# E4 X7 and the google-genai half of the differential retry tests. google-genai 3.12.0
# retries only when HttpRetryOptions are configured (tenacity wait_exponential_jitter over
# APIError codes and httpx timeouts / connect errors). UsageGate forces one SDK attempt per
# guarded attempt and reproduces the policy itself.

JITTER = 0.37
OPTIONS = types.HttpRetryOptions(attempts=4, initial_delay=0.5, max_delay=3.0, exp_base=3.0)
REQUEST: dict[str, Any] = {
    "model": "gemini-2.5-flash",
    "contents": "hi",
    "config": {"max_output_tokens": 16, "thinking_config": {"thinking_budget": 0}},
}
SCENARIOS: dict[str, list[Step]] = {
    "500-500-ok": [Step(status=500), Step(status=500), Step()],
    "429-ok": [Step(status=429, headers={"retry-after": "30"}), Step()],
    "400-no-retry": [Step(status=400)],
    "exhausted": [Step(status=503)] * 5,
    "connect-error": [Step(connect_error=True), Step()],
    "read-error-not-retried": [Step(cut_after=0), Step()],
}


def _genai(fake: FakeProvider, retry: types.HttpRetryOptions | None) -> genai.Client:
    return genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            base_url="http://fake",
            retry_options=retry,
            client_args={"transport": fake.transport(httpx)},
        ),
    )


def _trace(fake: FakeProvider, sleeps: list[float], error: BaseException | None) -> tuple[Any, ...]:
    code = getattr(error, "code", None)
    outcome = "ok" if error is None else f"{type(error).__name__}:{code}"
    return len(fake.seen), tuple(round(s, 9) for s in sleeps), outcome


def _native(steps: list[Step], retry: types.HttpRetryOptions | None, mp: pytest.MonkeyPatch) -> Any:
    fake = FakeProvider(steps)
    sleeps: list[float] = []
    mp.setattr("tenacity.nap.time.sleep", sleeps.append)
    mp.setattr("tenacity.wait.random.uniform", lambda low, high: low + (high - low) * JITTER)
    error: BaseException | None = None
    sdk = _genai(fake, retry.model_copy() if retry else None)  # keep it: __del__ closes httpx
    try:
        sdk.models.generate_content(**REQUEST)
    except Exception as caught:  # noqa: BLE001 - the outcome is compared
        error = caught
    mp.undo()
    return _trace(fake, sleeps, error)


def _guarded(
    steps: list[Step], retry: types.HttpRetryOptions | None, tmp: Path, admission: FakeAdmission
) -> Any:
    fake = FakeProvider(steps)
    sleeps: list[float] = []
    ug = client(tmp, admission, sleep=sleeps.append, jitter=lambda: JITTER)
    error: BaseException | None = None
    try:
        ug.gemini.generate_content(_genai(fake, retry), **REQUEST)
    except Exception as caught:  # noqa: BLE001
        error = caught
    finally:
        ug.close()
    return _trace(fake, sleeps, error)


@pytest.mark.invariant("R7")
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_guarded_gemini_retries_match_the_sdk(
    scenario: str, tmp_path: Path, admission: FakeAdmission, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _native(SCENARIOS[scenario], OPTIONS, monkeypatch)
    assert _guarded(SCENARIOS[scenario], OPTIONS, tmp_path, admission) == native


@pytest.mark.invariant("R7")
def test_x7_default_client_makes_one_attempt(
    tmp_path: Path, admission: FakeAdmission, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X7: without HttpRetryOptions google-genai never retries (and neither does UsageGate)."""
    steps = [Step(status=503), Step()]
    native = _native(steps, None, monkeypatch)
    assert native == (1, (), "ServerError:503")
    assert _guarded(steps, None, tmp_path, admission) == native


@pytest.mark.invariant("R7")
def test_per_request_retry_options_override_the_client(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    request_options = types.HttpRetryOptions(attempts=2, initial_delay=0.25, jitter=0.0)
    steps = [Step(status=500), Step(status=500), Step()]
    request = {
        **REQUEST,
        "config": {**REQUEST["config"], "http_options": {"retry_options": request_options}},
    }
    fake = FakeProvider(steps)
    sleeps: list[float] = []
    ug = client(tmp_path, admission, sleep=sleeps.append, jitter=lambda: JITTER)
    with pytest.raises(genai.errors.ServerError):
        ug.gemini.generate_content(_genai(fake, OPTIONS), **request)
    ug.close()
    assert len(fake.seen) == 2
    assert sleeps == [0.25]
    kinds = by_kind(spool_facts(tmp_path / "spool"))
    assert kinds.count("attempt_intent") == 2
    assert kinds[-1] == "reservation_settled"


def get_weather(city: str) -> str:
    """Weather of a city."""
    return city


class Forecast(BaseModel):
    a_descriptive_property_name: str


def _call(tmp: Path, fake: FakeProvider, admission: FakeAdmission, config: Any) -> Any:
    with client(tmp, admission) as ug:
        return ug.gemini.generate_content(
            _genai(fake, None), model="gemini-2.5-flash", contents="hi", config=config
        )


@pytest.mark.parametrize(
    "config",
    [
        {"tools": [get_weather]},
        types.GenerateContentConfig(tools=[get_weather]),
        {"tools": [get_weather], "automatic_function_calling": {"maximum_remote_calls": 2}},
        {"automatic_continuation": True},
        {"automaticContinuation": True},
        types.GenerateContentConfig(automatic_continuation=True),
    ],
)
def test_several_requests_in_one_call_are_refused_before_admission(
    tmp_path: Path, admission: FakeAdmission, config: Any
) -> None:
    fake = FakeProvider()
    with pytest.raises(usagegate.UsageError, match="several billed requests"):
        _call(tmp_path, fake, admission, config)
    assert fake.seen == []
    assert not admission.admissions


@pytest.mark.parametrize(
    "config",
    [
        {"tools": [get_weather], "automatic_function_calling": {"disable": True}},
        types.GenerateContentConfig(
            tools=[get_weather],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        ),
        {"response_schema": Forecast, "response_mime_type": "application/json"},
        types.GenerateContentConfig(
            response_schema=Forecast, response_mime_type="application/json"
        ),
    ],
)
def test_functions_and_classes_in_the_config_are_accepted(
    tmp_path: Path, admission: FakeAdmission, config: Any
) -> None:
    fake = FakeProvider()
    _call(tmp_path, fake, admission, config)
    assert len(fake.seen) == 1
    assert len(admission.admissions) == 1


def test_an_unfinished_generation_is_not_resumed_behind_the_admission(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    """The SDK alone sends a second request here; under UsageGate the caller decides."""
    sent: list[bytes] = []
    unfinished = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "a"}]},
                "finishReason": "CONTINUATION",
                "continuationToken": "dG9rZW4=",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2,
        },
    }  # fmt: skip
    finished = json.loads(json.dumps(unfinished))
    finished["candidates"][0] = {"content": {"parts": [{"text": "b"}]}, "finishReason": "STOP"}

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json=unfinished if len(sent) % 2 else finished)

    def sdk() -> genai.Client:
        return genai.Client(
            api_key="k",
            http_options=types.HttpOptions(client_args={"transport": httpx.MockTransport(answer)}),
        )

    native = sdk()
    native.models.generate_content(**REQUEST)
    assert len(sent) == 2
    sent.clear()
    guarded = sdk()
    with client(tmp_path, admission) as ug:
        response = ug.gemini.generate_content(guarded, **REQUEST)
    assert len(sent) == len(admission.admissions) == 1
    assert response.candidates[0].continuation_token == b"token"
