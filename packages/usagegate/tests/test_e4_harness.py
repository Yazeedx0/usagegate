import importlib
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from testing.fake_provider import FakeProvider, Step

from usagegate.outcomes import inspect_exception
from usagegate_core.bounds.profiles import ProfileStatus, load_profiles

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments"))
e4: Any = importlib.import_module("e4")
ev: Any = importlib.import_module("evidence")

PROJECT = "proj_secret-name"
KEY = "sk-never-written"
PROVIDERS = ("openai", "anthropic", "google")
LATER = datetime.now(UTC) + timedelta(days=2)


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USAGEGATE_E4_AUTHORIZED", e4.AUTHORIZATION)
    monkeypatch.setenv("USAGEGATE_E4_ISOLATED_PROJECT", PROJECT)
    for probe in e4.PROBES.values():
        monkeypatch.setenv(probe.key_env, KEY)


def _run(fake: FakeProvider, out: Path, *args: str) -> Any:
    assert e4.main([*args, "--out", str(out)], transport=fake.transport(httpx)) == 0
    return ev.load(out.read_text("utf-8"))


def _billed(fake: FakeProvider, **changes: Any) -> Any:
    billed = [b for b in fake.billing if b.billed]
    report = ev.Billed(
        input_tokens=sum(b.input_tokens for b in billed),
        output_tokens=sum(b.output_tokens for b in billed),
        retrieved_at=LATER,
        source="fake billing log",
    )
    return replace(report, **changes)


# --------------------------------------------------------------------------- refusal


@pytest.mark.parametrize("experiment", ["X1", "X2", "X3", "X4", "X5", "X6"])
def test_paid_experiments_refuse_without_authorization(
    experiment: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("USAGEGATE_E4_AUTHORIZED", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-used")
    fake = FakeProvider()
    assert e4.main([experiment], transport=fake.transport(httpx)) == 2
    assert "refused" in capsys.readouterr().err
    assert not fake.seen


def test_authorization_also_needs_an_isolated_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USAGEGATE_E4_AUTHORIZED", e4.AUTHORIZATION)
    monkeypatch.delenv("USAGEGATE_E4_ISOLATED_PROJECT", raising=False)
    assert e4.main(["X3"], transport=FakeProvider().transport(httpx)) == 2


@pytest.mark.usefixtures("authorized")
@pytest.mark.parametrize(
    "limits", [["--max-usd", "0.000001"], ["--model", "a-model-without-a-price"]]
)
def test_a_run_that_could_cost_too_much_sends_nothing(limits: list[str]) -> None:
    fake = FakeProvider()
    assert e4.main(["X3", *limits], transport=fake.transport(httpx)) == 2
    assert not fake.seen


# --------------------------------------------------------------------------- runs


@pytest.mark.usefixtures("authorized")
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("experiment", ["X1", "X2", "X3", "X4", "X5", "X6"])
def test_evidence_holds_no_content_and_no_identity(
    experiment: str, provider: str, tmp_path: Path
) -> None:
    out = tmp_path / "evidence.json"
    fake = FakeProvider([Step(status=400, error_type="invalid_request_error")])
    evidence = _run(fake, out, experiment, "--provider", provider)
    text = out.read_text("utf-8")
    assert len(evidence.observations) == e4.SAMPLES[experiment] == len(fake.seen)
    for secret in (PROJECT, KEY, "scripted", "Say ok", "primes", "req_"):
        assert secret not in text
    assert evidence.dumps() == text


@pytest.mark.usefixtures("authorized")
@pytest.mark.parametrize("provider", PROVIDERS)
def test_unbilled_errors_become_registry_entries_that_expire(provider: str, tmp_path: Path) -> None:
    refused = [Step(status=429, error_type="rate_limit_error")] * ev.MIN_SAMPLES
    fake = FakeProvider([*refused, *[Step(status=403, error_type="rare")] * 3])
    evidence = _run(fake, tmp_path / "x2.json", "X2", "--provider", provider, "--n", "40")
    conclusion = ev.conclude(evidence, _billed(fake))
    assert conclusion.outcome is ev.Outcome.SUPPORTED
    assert conclusion.rejected == ((429, "rate_limit_error"),)  # three samples prove nothing
    (entry,) = ev.propose(evidence, conclusion)["non_billable_registry"]
    assert entry["experiment_ids"] == [evidence.evidence_id]
    verified = datetime.fromisoformat(entry["verified_at"])
    assert datetime.fromisoformat(entry["expires_at"]) - verified == ev.VALID_FOR


@pytest.mark.usefixtures("authorized")
def test_one_billed_error_refutes_the_claim(tmp_path: Path) -> None:
    errors = [Step(status=429, error_type="rate_limit_error")] * 29
    fake = FakeProvider([*errors, Step(status=429, error_type="rate_limit_error", bill=True)])
    evidence = _run(fake, tmp_path / "x2.json", "X2", "--n", "40")
    conclusion = ev.conclude(evidence, _billed(fake))
    assert conclusion.outcome is ev.Outcome.REFUTED
    assert ev.propose(evidence, conclusion) is None


@pytest.mark.usefixtures("authorized")
def test_errors_stay_uncertain_without_complete_billing_evidence(tmp_path: Path) -> None:
    fake = FakeProvider(default=Step(status=429, error_type="rate_limit_error"))
    evidence = _run(fake, tmp_path / "x2.json", "X2", "--n", "30")
    early = _billed(fake, retrieved_at=datetime.now(UTC) + timedelta(hours=1))
    for billed in (None, early):
        assert ev.conclude(evidence, billed).outcome is ev.Outcome.INCONCLUSIVE
    lost = replace(evidence.observations[0], status=None, error_type=None)
    evidence.observations.append(lost)
    assert ev.conclude(evidence, _billed(fake)).outcome is ev.Outcome.INCONCLUSIVE


@pytest.mark.usefixtures("authorized")
@pytest.mark.parametrize("provider", PROVIDERS)
def test_cancelled_streams_compare_the_bill_with_what_arrived(
    provider: str, tmp_path: Path
) -> None:
    fake = FakeProvider(default=Step(output_tokens=1000))
    evidence = _run(fake, tmp_path / "x5.json", "X5", "--provider", provider)
    billed = _billed(fake)
    assert ev.conclude(evidence, billed).outcome is ev.Outcome.SUPPORTED
    nothing_more = replace(billed, output_tokens=0)
    assert ev.conclude(evidence, nothing_more).outcome is ev.Outcome.INCONCLUSIVE


@pytest.mark.usefixtures("authorized")
@pytest.mark.parametrize("provider", PROVIDERS)
def test_stream_usage_semantics(provider: str, tmp_path: Path) -> None:
    evidence = _run(FakeProvider(), tmp_path / "x6.json", "X6", "--provider", provider)
    assert ev.conclude(evidence).outcome is ev.Outcome.SUPPORTED
    first = evidence.observations[0]
    falling = (ev.Tokens(output=9), ev.Tokens(output=2))
    evidence.observations[0] = replace(first, usage_events=falling)
    assert ev.conclude(evidence).outcome is ev.Outcome.REFUTED


@pytest.mark.usefixtures("authorized")
@pytest.mark.parametrize("provider", PROVIDERS)
def test_input_bound_is_tested_with_tools_and_turns(provider: str, tmp_path: Path) -> None:
    evidence = _run(FakeProvider(), tmp_path / "x4.json", "X4", "--provider", provider)
    assert {o.messages for o in evidence.observations} == {1, 3, 5}
    assert {o.tools for o in evidence.observations} == {0, 1, 2}
    seen = evidence.observations[0]
    evidence.observations[0] = replace(seen, usage=ev.Tokens(input=seen.text_bytes + 10_000))
    assert ev.conclude(evidence).outcome is ev.Outcome.REFUTED


# --------------------------------------------------------------------------- output cap


def _capped(provider: str, *usage: tuple[int, int]) -> Any:
    now = datetime.now(UTC).isoformat()
    return ev.Evidence(
        experiment="X3",
        provider=provider,
        model=e4.PROBES[provider].model,
        started_at=now,
        project_ref=None,
        sdk_versions={},
        observations=[
            ev.Observation(
                sent_at=now, status=200, cap=100, usage=ev.Tokens(output=out, reasoning=thought)
            )
            for out, thought in usage
        ],
    )


@pytest.mark.invariant("B1")
def test_the_output_cap_needs_a_run_that_tested_it() -> None:
    n = ev.MIN_SAMPLES
    for usage, outcome in (
        ([(100, 60)] * n, ev.Outcome.SUPPORTED),
        ([(100, 60)] * (n - 1), ev.Outcome.INCONCLUSIVE),
        ([(99, 60)] * n, ev.Outcome.INCONCLUSIVE),
        ([(100, 0)] * n, ev.Outcome.INCONCLUSIVE),
        ([(100, 60)] * n + [(101, 60)], ev.Outcome.REFUTED),
    ):
        assert ev.conclude(_capped("openai", *usage)).outcome is outcome


@pytest.mark.usefixtures("authorized")
def test_a_run_stops_when_the_cap_does_not_hold(tmp_path: Path) -> None:
    class Uncapped(FakeProvider):
        def reply(self, method: str, path: str, headers: dict[str, str], body: bytes) -> Any:
            sent = json.loads(body)
            sent.pop("max_completion_tokens")
            return super().reply(method, path, headers, json.dumps(sent).encode())

    evidence = _run(Uncapped(default=Step(output_tokens=5000)), tmp_path / "x3.json", "X3")
    assert len(evidence.observations) == 1
    assert ev.conclude(evidence).outcome is ev.Outcome.REFUTED


def test_a_verified_profile_covers_one_model_and_expires() -> None:
    evidence = _capped("openai", *[(100, 60)] * ev.MIN_SAMPLES)
    proposal = ev.propose(evidence, ev.conclude(evidence))
    (profile,) = load_profiles(json.dumps({"profiles": proposal["bound_profiles"]})).profiles
    assert profile.model_prefix == evidence.model
    verified = datetime.fromisoformat(evidence.started_at)
    assert profile.effective_status(verified) is ProfileStatus.VERIFIED
    assert profile.effective_status(verified + ev.VALID_FOR) is ProfileStatus.PROVISIONAL


def test_a_profile_without_documentation_is_not_proposed() -> None:
    evidence = replace(
        _capped("openai", *[(100, 60)] * ev.MIN_SAMPLES), experiment="X4", observations=[]
    )
    with pytest.raises(ev.EvidenceError, match="doc_refs"):
        ev.propose(evidence, ev.Conclusion(outcome=ev.Outcome.SUPPORTED, statement=""))


# --------------------------------------------------------------------------- agreement with the SDK


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_error_types_match_what_the_sdk_looks_up(provider: str) -> None:
    fake = FakeProvider(default=Step(status=429, error_type="rate_limit_error"))
    sdk = importlib.import_module(provider)
    client = (sdk.OpenAI if provider == "openai" else sdk.Anthropic)(
        api_key="test", max_retries=0, http_client=httpx2.Client(transport=fake.transport(httpx2))
    )
    create = client.chat.completions.create if provider == "openai" else client.messages.create
    with pytest.raises(sdk.RateLimitError) as caught:
        create(model="m", messages=[{"role": "user", "content": "hi"}], max_tokens=5)
    assert inspect_exception(caught.value).error_type == ev.error_type(caught.value.response.json())


@pytest.mark.invariant("R7")
def test_x7_offline_matches_the_retry_profile(tmp_path: Path) -> None:
    out = tmp_path / "x7.json"
    assert e4.main(["X7", "--out", str(out)]) == 0
    evidence = ev.load(out.read_text("utf-8"))
    assert evidence.findings["default_attempts"] == 1
    assert ev.conclude(evidence).outcome is ev.Outcome.SUPPORTED


def test_the_command_reads_an_evidence_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "x3.json"
    path.write_text(_capped("openai", *[(100, 60)] * ev.MIN_SAMPLES).dumps(), "utf-8")
    assert ev.main([str(path)]) == 0
    assert '"status": "verified"' in capsys.readouterr().out
    path.write_text(path.read_text("utf-8").replace("e4-evidence/1", "other/1"), "utf-8")
    with pytest.raises(ev.EvidenceError):
        ev.main([str(path)])
