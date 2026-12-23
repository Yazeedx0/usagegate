import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import openai
import pytest
from google import genai
from google.genai import types
from sdk_harness import (
    FakeAdmission,
    admission_fixture,  # noqa: F401 - pytest fixtures
    anyio_backend_fixture,  # noqa: F401
    async_client,
    client,
    spool_facts,
)
from testing.fake_provider.batches import FakeBatches

import usagegate
from usagegate import BatchStatus
from usagegate_core.events import AttemptOutcome, Fact, FactKind
from usagegate_core.money import round_settlement
from usagegate_core.pricing import builtin_catalog_for
from usagegate_core.pricing.engine import BillableUsage, CatalogStack, PricingContext

# ADR-0025. The real provider SDKs submit to an in-memory batch API.

PROVIDERS = ("openai", "anthropic", "google")
MODELS = {"openai": "gpt-4o-mini", "anthropic": "claude-haiku-4-5", "google": "gemini-2.5-flash"}
EXACT, UNCERTAIN = AttemptOutcome.EXACT, AttemptOutcome.UNCERTAIN
NOT_DISPATCHED = AttemptOutcome.NOT_DISPATCHED


def request(provider: str, model: str | None = None) -> dict[str, Any]:
    model = model or MODELS[provider]
    if provider == "google":
        config = {"max_output_tokens": 16, "thinking_config": {"thinking_budget": 0}}
        return {"model": model, "contents": "hi", "config": config}
    return {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}


def items(provider: str, *names: str) -> list[tuple[str, dict[str, Any]]]:
    return [(name, request(provider)) for name in names]


def sdk(provider: str, fake: FakeBatches) -> Any:
    http = httpx2.Client(transport=fake.transport(httpx2))
    if provider == "openai":
        return openai.OpenAI(api_key="k", base_url="http://fake/v1", http_client=http)
    if provider == "anthropic":
        return anthropic.Anthropic(api_key="k", base_url="http://fake", http_client=http)
    return genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            base_url="http://fake", client_args={"transport": fake.transport(httpx)}
        ),
    )


def calls(ug: Any, provider: str) -> Any:
    return ug.gemini if provider == "google" else getattr(ug, provider)


def finished(directory: Path) -> list[Fact]:
    return [f for f in spool_facts(directory) if f.kind is FactKind.ATTEMPT_FINISHED]


def charge(provider: str, *, batch: bool) -> int:
    """The price of one fake request (20 input and 7 output tokens), without the SDK."""
    tier = {"openai": "default", "anthropic": "standard", "google": "standard"}[provider]
    attributes = {"service_tier": tier, **({"processing": "batch"} if batch else {})}
    usage = BillableUsage.of({"input.text": 20, "output.text": 7})
    context = PricingContext.of(provider, MODELS[provider], datetime.now(UTC), attributes)
    price = CatalogStack(builtin_catalog_for(provider)).price(usage, context)
    return round_settlement(price.exact_total).rounded.nanos


@pytest.mark.parametrize("provider", PROVIDERS)
def test_every_request_is_reserved_and_settled_with_its_own_identity(
    provider: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeBatches()
    with client(tmp_path, admission) as ug:
        names = ("a", "b", "c")
        one = ug.quote("google" if provider == "google" else provider, *_shape(provider))
        batch = calls(ug, provider).submit_batch(sdk(provider, fake), items(provider, *names))
        assert admission.held_nano == 3 * one.hold_nano
        assert batch.refresh() is BatchStatus.RUNNING
        with pytest.raises(usagegate.UsageError, match="has not ended"):
            next(batch.results())
        intents = [f for f in spool_facts(tmp_path / "spool") if f.kind is FactKind.ATTEMPT_INTENT]
        assert len({f.intent_id for f in intents}) == 3
        assert {f.attempt_no for f in intents} == {1, 2, 3}

        fake.state = "done"
        assert batch.wait() is BatchStatus.ENDED
        results = {r.custom_id: r for r in batch.results()}
        assert set(results) == set(names)
        assert all(r.outcome is EXACT and r.response is not None for r in results.values())
        assert batch.settled
        assert batch.outcomes == Counter({EXACT: 3})
        done = finished(tmp_path / "spool")
        by_number = {f.attempt_no: f.intent_id for f in intents}
        assert {f.attempt_no: f.intent_id for f in done} == by_number
        for fact in done:
            assert fact.usage is not None
            assert {k: n for k, n in fact.usage.confirmed if n} == {
                "input.text": 20,
                "output.text": 7,
            }
            assert ("processing", "batch") in fact.usage.attributes
        assert spool_facts(tmp_path / "spool")[-1].kind is FactKind.RESERVATION_SETTLED
        assert calls(ug, provider).batches(sdk(provider, fake)) == []
    assert fake.creations == 1


def _shape(provider: str) -> tuple[str, dict[str, Any]]:
    api = {"openai": "chat.completions", "anthropic": "messages", "google": "generate_content"}
    asked = request(provider)
    if provider == "google":
        asked["contents"] = [{"role": "user", "parts": [{"text": "hi"}]}]
    return api[provider], asked


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_batch_discount_applies_to_usage_and_not_to_the_hold(provider: str) -> None:
    assert 0 < charge(provider, batch=True) < charge(provider, batch=False)


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_requests_without_a_response_stay_charged_unless_the_provider_is_trusted(
    provider: str, trusted: bool, tmp_path: Path, admission: FakeAdmission
) -> None:
    script = {"b": "expired", "c": "cancelled", "d": "missing", "e": "error"}
    fake = FakeBatches(script=script, state="done")
    with client(tmp_path, admission, trust_batch_results=trusted) as ug:
        batch = calls(ug, provider).submit_batch(
            sdk(provider, fake), items(provider, "a", "b", "c", "d", "e")
        )
        batch.wait()
        outcomes = {r.custom_id: r.outcome for r in batch.results()}
    free = NOT_DISPATCHED if trusted else UNCERTAIN
    # OpenAI answers a bad request with an HTTP 400, which only the verified registry releases.
    bad = free if provider == "anthropic" else UNCERTAIN
    assert outcomes == {"a": EXACT, "b": free, "c": free, "e": bad}
    facts = {f.attempt_no: f for f in finished(tmp_path / "spool")}
    assert facts[4].outcome is UNCERTAIN, "no result is never a proof"
    assert facts[4].error_class == "batch:missing"
    assert "expired" in (facts[2].error_class or "")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_cancelling_settles_what_ran(
    provider: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeBatches(script={"b": "cancelled"})
    with client(tmp_path, admission) as ug:
        batch = calls(ug, provider).submit_batch(sdk(provider, fake), items(provider, "a", "b"))
        assert batch.cancel() is BatchStatus.ENDED
        batch.settle()
    # A cancelled Gemini job has no results.
    exact = 0 if provider == "google" else 1
    assert batch.outcomes == Counter({EXACT: exact, UNCERTAIN: 2 - exact})


def test_another_process_settles_from_the_ticket(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches()
    with client(tmp_path, admission) as ug:
        first = ug.openai.submit_batch(
            sdk("openai", fake), items("openai", "user-17@example.test", "b"), tags={"team": "x"}
        )
    ticket = next((tmp_path / "spool" / "batches").iterdir())
    assert ticket.stat().st_mode & 0o077 == 0
    assert "example.test" not in ticket.read_text(), "tickets keep digests of custom ids"
    fake.state = "done"
    with client(tmp_path, admission) as later:
        (batch,) = later.openai.batches(sdk("openai", fake))
        assert batch.id == first.id
        assert batch.provider_batch_id == first.provider_batch_id
        batch.wait()
        assert batch.settle() == {EXACT: 2}
        with pytest.raises(usagegate.UsageError, match="no open batch"):
            later.openai.batch(sdk("openai", fake), first.id)
    facts = spool_facts(tmp_path / "spool")
    assert len({f.reservation_id for f in facts}) == 1
    (settled,) = [f for f in facts if f.kind is FactKind.RESERVATION_SETTLED]
    assert dict(settled.tags or ())["team"] == "x"


def test_reading_can_stop_and_start_again(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches(state="done")
    with client(tmp_path, admission) as ug:
        batch = ug.openai.submit_batch(sdk("openai", fake), items("openai", "a", "b", "c"))
        batch.wait()
        reading = batch.results()
        assert next(reading).custom_id == "c"
        reading.close()
        assert not batch.settled
        assert len(finished(tmp_path / "spool")) == 1, "what was read is already durable"
        assert batch.settle() == {EXACT: 3}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_unanswered_creation_is_never_repeated(
    provider: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeBatches(create_status=500)
    api = sdk(provider, fake)
    with client(tmp_path, admission) as ug:
        with pytest.raises(Exception) as caught:  # noqa: PT011 - the provider's own exception
            calls(ug, provider).submit_batch(api, items(provider, "a", "b"))
        assert type(caught.value).__module__.split(".")[0] in ("openai", "anthropic", "google")
        assert "may exist" in caught.value.__notes__[0]
        assert fake.creations == 1
        assert finished(tmp_path / "spool") == []
        (batch,) = calls(ug, provider).batches(api)
        fake.state = "done"
        if provider == "anthropic":  # its batches carry nothing that identifies them
            with pytest.raises(usagegate.UsageError, match="attach"):
                batch.refresh()
            batch.attach(next(iter(fake.jobs)))
        assert batch.wait() is BatchStatus.ENDED
        assert batch.settle() == {EXACT: 2}
    assert fake.creations == 1


@pytest.mark.parametrize("trusted", [False, True])
def test_a_refused_creation(trusted: bool, tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches(create_status=400)
    with client(tmp_path, admission, trust_batch_results=trusted) as ug:
        with pytest.raises(openai.BadRequestError):
            ug.openai.submit_batch(sdk("openai", fake), items("openai", "a", "b"))
        assert ug.openai.batches(sdk("openai", fake)) == []
    outcome = NOT_DISPATCHED if trusted else UNCERTAIN
    assert [f.outcome for f in finished(tmp_path / "spool")] == [outcome] * 2
    assert spool_facts(tmp_path / "spool")[-1].kind is FactKind.RESERVATION_SETTLED


def test_no_connection_is_a_proof(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches(connect_error=True)
    with client(tmp_path, admission) as ug, pytest.raises(anthropic.APIConnectionError):
        ug.anthropic.submit_batch(sdk("anthropic", fake), items("anthropic", "a"))
    assert [f.outcome for f in finished(tmp_path / "spool")] == [NOT_DISPATCHED]


def test_a_denied_part_submits_nothing(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches()
    with client(tmp_path, admission) as ug:
        first = ug.quote("openai", *_shape("openai")).hold_nano
        admission.limit_nano = first  # enough for one of the two models
        both = [("a", request("openai")), ("b", request("openai", "gpt-4o"))]
        with pytest.raises(usagegate.BudgetExceeded):
            ug.openai.submit_batch(sdk("openai", fake), both)
    kinds = Counter(f.kind for f in spool_facts(tmp_path / "spool"))
    assert kinds == {FactKind.RESERVATION_ABANDONED: 2}
    assert not fake.files
    assert not fake.creations
    assert not list((tmp_path / "spool" / "batches").glob("*"))


def test_no_admission_no_batch(tmp_path: Path, admission: FakeAdmission) -> None:
    admission.fail_statuses = [503] * 20
    fake = FakeBatches()
    with (
        client(tmp_path, admission) as ug,
        pytest.raises(usagegate.EnforcementUnavailable),
    ):
        ug.openai.submit_batch(sdk("openai", fake), items("openai", "a"))
    assert not fake.files


def test_large_batches_use_several_reservations(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches(state="done")
    names = [f"r{n}" for n in range(250)]
    with client(tmp_path, admission) as ug:
        batch = ug.openai.submit_batch(sdk("openai", fake), items("openai", *names))
        assert len(admission.admissions) == 3
        batch.wait()
        assert batch.settle() == {EXACT: 250}
    settled = [f for f in spool_facts(tmp_path / "spool") if f.kind is FactKind.RESERVATION_SETTLED]
    assert sorted(f.attempts or 0 for f in settled) == [50, 100, 100]
    assert len({(f.reservation_id, f.attempt_no) for f in finished(tmp_path / "spool")}) == 250


def test_polling_extends_the_reservations(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches()
    with client(tmp_path, admission) as ug:
        batch = ug.openai.submit_batch(sdk("openai", fake), items("openai", "a"))
        batch.refresh()  # the fake grants 600 s, less than half of the lease
        assert admission.requests[-1].endswith("/extend")
        admission.fail_statuses = [409]
        assert batch.refresh() is BatchStatus.RUNNING, "an expired reservation is no reason to stop"
        count = len(admission.requests)
        batch.refresh()
        assert len(admission.requests) == count


def test_forgetting_keeps_the_cost(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches()
    with client(tmp_path, admission) as ug:
        batch = ug.openai.submit_batch(sdk("openai", fake), items("openai", "a", "b"))
        batch.forget()
        assert ug.openai.batches(sdk("openai", fake)) == []
        with pytest.raises(usagegate.UsageError, match="settled"):
            batch.refresh()
    assert [f.outcome for f in finished(tmp_path / "spool")] == [UNCERTAIN] * 2


def test_repeated_and_foreign_results_are_not_accounted_for(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeBatches(state="done")
    with client(tmp_path, admission) as ug:
        batch = ug.openai.submit_batch(sdk("openai", fake), items("openai", "a"))
        batch.wait()
        job = next(iter(fake.jobs.values()))
        job["requests"] += [job["requests"][0], {**job["requests"][0], "custom_id": "other"}]
        batch.refresh()
        assert [r.outcome for r in batch.results()] == [None, EXACT, None]
    assert len(finished(tmp_path / "spool")) == 1


def test_refused_requests(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches()
    api = sdk("openai", fake)
    with client(tmp_path, admission) as ug:
        for wrong, message in (
            ([], "at least one"),
            (items("openai", "a", "a"), "own custom_id"),
            ([("a", {**request("openai"), "stream": True})], "stream"),
        ):
            with pytest.raises(usagegate.UsageError, match=message):
                ug.openai.submit_batch(api, wrong)
        with pytest.raises(usagegate.UsageError, match="not supported"):
            ug.provider("groq").submit_batch(api, items("openai", "a"))
        with pytest.raises(usagegate.UsageError, match="support chat"):
            ug.openai.submit_batch(api, items("openai", "a"), api="images")
        assert admission.requests == []
        with pytest.raises(usagegate.UnboundedRequest):
            ug.openai.submit_batch(api, [("a", {**request("openai"), "model": "unknown"})])
    assert admission.admissions == {}
    assert fake.creations == 0


def test_the_ticket_exists_before_the_batch(
    tmp_path: Path, admission: FakeAdmission, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBatches()
    seen: list[tuple[int, int]] = []
    reply = fake.reply

    def watch(method: str, path: str, body: bytes) -> tuple[int, Any]:
        if path.endswith("/batches") and method == "POST":
            tickets = [
                json.loads(p.read_text()) for p in (tmp_path / "spool" / "batches").glob("*.json")
            ]
            intents = [
                f for f in spool_facts(tmp_path / "spool") if f.kind is FactKind.ATTEMPT_INTENT
            ]
            seen.append((len(tickets), len(intents)))
            assert tickets[0]["provider_batch_id"] is None
        return reply(method, path, body)

    monkeypatch.setattr(fake, "reply", watch)
    with client(tmp_path, admission) as ug:
        ug.openai.submit_batch(sdk("openai", fake), items("openai", "a", "b"))
    assert seen == [(1, 2)]


@pytest.mark.anyio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_async_batches(provider: str, tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeBatches(script={"b": "missing"})
    api: Any
    http = httpx2.AsyncClient(transport=fake.transport(httpx2, aio=True))
    if provider == "openai":
        api = openai.AsyncOpenAI(api_key="k", base_url="http://fake/v1", http_client=http)
    elif provider == "anthropic":
        api = anthropic.AsyncAnthropic(api_key="k", base_url="http://fake", http_client=http)
    else:
        options = types.HttpOptions(
            base_url="http://fake",
            async_client_args={"transport": fake.transport(httpx, aio=True)},
        )
        api = genai.Client(api_key="k", http_options=options)
    async with async_client(tmp_path, admission) as ug:
        batch = await calls(ug, provider).submit_batch(api, items(provider, "a", "b"))
        assert await batch.refresh() is BatchStatus.RUNNING
        fake.state = "done"
        (again,) = calls(ug, provider).batches(api)
        await again.wait()
        assert await again.settle() == {EXACT: 1, UNCERTAIN: 1}
        denied = items(provider, "x")
        admission.deny_all = True
        with pytest.raises(usagegate.BudgetExceeded):
            await calls(ug, provider).submit_batch(api, denied)
    assert fake.creations == 1
