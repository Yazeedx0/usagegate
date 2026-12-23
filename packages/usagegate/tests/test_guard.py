import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import openai
import pytest
from google import genai
from google.genai import types
from pydantic import BaseModel
from sdk_harness import (
    FakeAdmission,
    admission_fixture,  # noqa: F401 - pytest fixtures
    anyio_backend_fixture,  # noqa: F401
    async_client,
    client,
    spool_facts,
)
from testing.fake_provider import FakeProvider, Step

import usagegate
from usagegate_core.events import AttemptOutcome, FactKind

CHAT: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 16,
}
MESSAGE = {**CHAT, "model": "claude-haiku-4-5"}


def oai(fake: FakeProvider, **options: Any) -> openai.OpenAI:
    http = httpx2.Client(transport=fake.transport(httpx2))
    return openai.OpenAI(api_key="k", http_client=http, **options)


def outcomes(tmp_path: Path) -> list[AttemptOutcome | None]:
    facts = spool_facts(tmp_path / "spool")
    return [f.outcome for f in facts if f.kind is FactKind.ATTEMPT_FINISHED]


EXACT = AttemptOutcome.EXACT


def test_model_calls_are_metered_and_answered_natively(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    original = oai(fake)
    with client(tmp_path, admission) as ug:
        api = ug.guard(original)
        assert isinstance(api, openai.OpenAI)
        chat: Any = api.chat
        reply = chat.completions.create(**CHAT, temperature=openai.NOT_GIVEN, stream=False)
        assert isinstance(reply, openai.types.chat.ChatCompletion)
        raw = api.chat.completions.with_raw_response.create(**CHAT)
        assert raw.headers is not None
        assert raw.parse().usage is not None
        api.chat.with_raw_response.completions.create(**CHAT)
        with api.chat.completions.create(**CHAT, stream=True) as events:
            assert list(events)
        api.responses.create(model="gpt-4o-mini", input="hi", max_output_tokens=16)
        api.embeddings.create(model="text-embedding-3-small", input="hi")
    assert outcomes(tmp_path) == [EXACT] * 6
    assert len(fake.seen) == 6
    original.chat.completions.create(**CHAT)
    assert len(fake.seen) == 7, "the client that was passed in is unchanged"
    assert len(outcomes(tmp_path)) == 6


def test_everything_else_is_refused(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        api: Any = ug.guard(oai(fake))
        calls: tuple[Callable[[], Any], ...] = (
            lambda: api.images.generate(prompt="x"),
            lambda: api.batches.create(input_file_id="f"),
            lambda: api.audio.speech.create(input="x"),
            lambda: api.completions.create(prompt="x"),
            lambda: api.beta.assistants.list(limit=1),
            lambda: api.chat.completions.stream(**CHAT),
            lambda: api.with_raw_response.chat.completions.create(**CHAT),
            lambda: api.responses.compact(model="m"),
            lambda: api.post("/chat/completions", cast_to=object, body=CHAT),
            lambda: api.request(object, None),
        )
        for call in calls:
            with pytest.raises(usagegate.UsageError, match="not metered"):
                call()
    assert fake.seen == []


def test_no_resource_of_the_sdk_is_open(tmp_path: Path, admission: FakeAdmission) -> None:
    """A resource that a later SDK version adds must not pass through unmetered."""
    fake = FakeProvider()
    allowed = {"chat", "beta", "responses", "embeddings", "models", "files"}
    with client(tmp_path, admission) as ug:
        api: Any = ug.guard(oai(fake))
        claude: Any = ug.guard(anthropic.Anthropic(api_key="k"))
        for guarded, free in ((api, allowed), (claude, {"messages", "beta", "models", "files"})):
            for name in vars(type(guarded).__mro__[0]):
                value = getattr(guarded, name, None) if not name.startswith("_") else None
                module = type(value).__module__
                if ".resources." in module:
                    assert name in free, name


def test_copies_stay_guarded(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        api: Any = ug.guard(oai(fake), tags={"team": "a"})
        api.with_options(timeout=5).chat.completions.create(**CHAT)
        api.copy().chat.completions.create(**CHAT)
    assert outcomes(tmp_path) == [EXACT] * 2


def test_retries_belong_to_usagegate(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(status=500), Step()])
    with client(tmp_path, admission, sleep=lambda _: None) as ug:
        ug.guard(oai(fake, max_retries=1)).chat.completions.create(**CHAT)
    assert outcomes(tmp_path) == [AttemptOutcome.UNCERTAIN, EXACT]


def test_structured_output(tmp_path: Path, admission: FakeAdmission) -> None:
    class Answer(BaseModel):
        text: str

    fake = FakeProvider()
    with (
        client(tmp_path, admission) as ug,
        pytest.raises(Exception, match="Answer"),  # the fake's text is not JSON
    ):
        ug.guard(oai(fake)).chat.completions.parse(**CHAT, response_format=Answer)
    assert len(admission.admissions) == 1
    assert outcomes(tmp_path) == [AttemptOutcome.UNCERTAIN]


def test_anthropic(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    http = httpx2.Client(transport=fake.transport(httpx2))
    with client(tmp_path, admission) as ug:
        api: Any = ug.guard(anthropic.Anthropic(api_key="k", http_client=http))
        api.messages.create(**MESSAGE)
        api.beta.messages.create(**MESSAGE)
        with api.messages.create(**MESSAGE, stream=True) as events:
            assert list(events)
        calls: tuple[Callable[[], Any], ...] = (
            lambda: api.messages.batches.create(requests=[]),
            lambda: api.messages.stream(**MESSAGE),
            lambda: api.beta.agents.create(name="x"),
        )
        for refused in calls:
            with pytest.raises(usagegate.UsageError, match="not metered"):
                refused()
    assert outcomes(tmp_path) == [EXACT] * 3


def test_gemini(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    options = types.HttpOptions(
        base_url="http://fake", client_args={"transport": fake.transport(httpx)}
    )
    config = {"max_output_tokens": 16, "thinking_config": {"thinking_budget": 0}}
    request: dict[str, Any] = {"model": "gemini-2.5-flash", "contents": "hi", "config": config}
    with client(tmp_path, admission) as ug:
        api: Any = ug.guard(genai.Client(api_key="k", http_options=options))
        assert isinstance(api, genai.Client)
        api.models.generate_content(**request)
        assert list(api.models.generate_content_stream(**request))
        for refused in (
            lambda: api.models.generate_images(prompt="x"),
            lambda: api.batches.create(model="m", src="s"),
            lambda: api.chats.create(model="x"),
            lambda: api.interactions.create(x=1),
        ):
            with pytest.raises(usagegate.UsageError, match="not metered"):
                refused()
        with pytest.raises(usagegate.UsageError, match="only synchronous"):
            _ = api.aio
    assert outcomes(tmp_path) == [EXACT] * 2


def test_the_provider_is_never_guessed_from_the_protocol(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    groq = oai(fake, base_url="https://api.groq.com/openai/v1")
    with client(tmp_path, admission) as ug:
        with pytest.raises(usagegate.UsageError, match="name the provider"):
            ug.guard(groq)
        ug.guard(groq, provider="groq").chat.completions.create(
            **{**CHAT, "model": "llama-3.3-70b-versatile"}
        )
        with pytest.raises(usagegate.UsageError, match=r"AsyncClient"):
            ug.guard(openai.AsyncOpenAI(api_key="k"))
        with pytest.raises(usagegate.UsageError, match="cannot guard"):
            ug.guard(object())
    (fact,) = [f for f in spool_facts(tmp_path / "spool") if f.outcome is not None]
    assert fact.usage is not None
    assert fact.usage.provider == "groq"


@pytest.mark.anyio
async def test_concurrent_agents_keep_their_own_tags(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    http = httpx2.AsyncClient(transport=fake.async_transport(httpx2))
    async with async_client(tmp_path, admission, tags={"team": "t", "agent": "none"}) as ug:
        api = ug.guard(openai.AsyncOpenAI(api_key="k", http_client=http))

        async def agent(name: str) -> None:
            with usagegate.tags(agent=name):
                await asyncio.sleep(0)
                await api.chat.completions.create(**CHAT)
                with usagegate.tags(step="2"):
                    stream = await api.chat.completions.create(**CHAT, stream=True)
                    async with stream as events:
                        assert [e async for e in events]

        await asyncio.gather(agent("a"), agent("b"))
        await api.chat.completions.create(**CHAT)
    settled = [
        dict(f.tags or ())
        for f in spool_facts(tmp_path / "spool")
        if f.kind is FactKind.RESERVATION_SETTLED
    ]
    assert sorted(t["agent"] for t in settled) == ["a", "a", "b", "b", "none"]
    assert sorted(t["agent"] for t in settled if "step" in t) == ["a", "b"]
    assert all(t["team"] == "t" for t in settled)


def _sync_api(ug: Any, fake: FakeProvider, vendor: str) -> Any:
    http = httpx2.Client(transport=fake.transport(httpx2))
    if vendor == "openai":
        return ug.guard(openai.OpenAI(api_key="k", http_client=http)).chat.completions
    return ug.guard(anthropic.Anthropic(api_key="k", http_client=http)).messages


@pytest.mark.parametrize("vendor", ["openai", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
def test_raw_responses(vendor: str, stream: bool, tmp_path: Path, admission: FakeAdmission) -> None:
    with client(tmp_path, admission) as ug:
        api = _sync_api(ug, FakeProvider(), vendor)
        request = CHAT if vendor == "openai" else MESSAGE
        raw = api.with_raw_response.create(**request, stream=stream)
        assert raw.headers["content-type"]
        body = raw.parse()
        assert list(body) if stream else body.usage
    assert outcomes(tmp_path) == [EXACT]


@pytest.mark.anyio
@pytest.mark.parametrize("vendor", ["openai", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
async def test_raw_responses_async(
    vendor: str, stream: bool, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    http = httpx2.AsyncClient(transport=fake.async_transport(httpx2))
    async with async_client(tmp_path, admission) as ug:
        api: Any
        if vendor == "openai":
            api = ug.guard(openai.AsyncOpenAI(api_key="k", http_client=http)).chat.completions
        else:
            api = ug.guard(anthropic.AsyncAnthropic(api_key="k", http_client=http)).messages
        request = CHAT if vendor == "openai" else MESSAGE
        raw = await api.with_raw_response.create(**request, stream=stream)
        assert raw.headers["content-type"]
        body = raw.parse()
        if vendor == "anthropic":
            body = await body
        assert [e async for e in body] if stream else body.usage
    assert outcomes(tmp_path) == [EXACT]


@pytest.mark.anyio
@pytest.mark.parametrize("vendor", ["openai", "anthropic"])
async def test_an_async_raw_stream_left_early_is_closed(
    vendor: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    http = httpx2.AsyncClient(transport=FakeProvider().async_transport(httpx2))
    async with async_client(tmp_path, admission) as ug:
        raw: Any
        if vendor == "openai":
            chat: Any = ug.guard(openai.AsyncOpenAI(api_key="k", http_client=http)).chat
            raw = await chat.completions.with_raw_response.create(**CHAT, stream=True)
        else:
            claude: Any = ug.guard(anthropic.AsyncAnthropic(api_key="k", http_client=http))
            raw = await claude.messages.with_raw_response.create(**MESSAGE, stream=True)
        found = raw.parse()
        async with await found if vendor == "anthropic" else found as events:
            await events.__anext__()
        assert events.opened.http_response.is_closed


@pytest.mark.parametrize("vendor", ["openai", "anthropic"])
def test_streaming_responses(vendor: str, tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        api = _sync_api(ug, fake, vendor).with_streaming_response
        request = CHAT if vendor == "openai" else MESSAGE
        with api.create(**request) as response:
            assert response.parse().usage
        with api.create(**request, stream=True) as response:
            with pytest.raises(usagegate.UsageError, match="does not offer iter_lines"):
                response.iter_lines()
            assert list(response.parse())
        with api.create(**request, stream=True) as response:
            assert response.headers
        assert len(outcomes(tmp_path)) == 3
    assert outcomes(tmp_path)[:2] == [EXACT] * 2
    assert outcomes(tmp_path)[2] is not EXACT, "nothing was read"


@pytest.mark.parametrize("vendor", ["openai", "anthropic"])
def test_a_raw_stream_left_early_is_closed_and_not_exact(
    vendor: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    with client(tmp_path, admission) as ug:
        api = _sync_api(ug, FakeProvider(), vendor)
        request = CHAT if vendor == "openai" else MESSAGE
        raw = api.with_raw_response.create(**request, stream=True)
        with raw.parse() as events:
            next(events)
        assert events.opened.http_response.is_closed
    (outcome,) = outcomes(tmp_path)
    assert outcome in (AttemptOutcome.UNCERTAIN, AttemptOutcome.LOWER_BOUND)
