from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import pytest
from common import async_openai, check_books
from google import genai
from google.genai import types
from pydantic_ai import Agent
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.openai import OpenAIProvider
from sdk_harness import FakeAdmission, admission_fixture, anyio_backend_fixture, async_client

import usagegate
from testing.fake_provider import FakeProvider, Step

pytestmark = pytest.mark.anyio


async def _both(agent: Agent[None, str]) -> None:
    assert (await agent.run("hi")).output
    async with agent.run_stream("hi") as result:
        assert await result.get_output()


async def test_openai(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(tool_calls=(("now", "{}"),))])
    async with async_client(tmp_path, admission) as ug:
        provider = OpenAIProvider(openai_client=ug.guard(async_openai(fake)))
        agent = Agent(
            OpenAIChatModel("gpt-4o-mini", provider=provider), model_settings={"max_tokens": 16}
        )

        @agent.tool_plain
        def now() -> str:
            return "noon"

        await _both(agent)
        responses = OpenAIResponsesModel("gpt-4o-mini", provider=provider)
        await _both(Agent(responses, model_settings={"max_tokens": 16}))
    assert len(fake.seen) == 5
    check_books(tmp_path, fake, admission)


async def test_anthropic(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    http = httpx2.AsyncClient(transport=fake.async_transport(httpx2))
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(anthropic.AsyncAnthropic(api_key="k", http_client=http))
        model = AnthropicModel("claude-haiku-4-5", provider=AnthropicProvider(anthropic_client=api))
        await _both(Agent(model, model_settings={"max_tokens": 16}))
    check_books(tmp_path, fake, admission)


async def test_google(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    options = types.HttpOptions(
        base_url="http://fake", async_client_args={"transport": fake.async_transport(httpx)}
    )
    settings: Any = {"max_tokens": 16, "google_thinking_config": {"thinking_budget": 0}}
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(genai.Client(api_key="k", http_options=options))
        model = GoogleModel("gemini-2.5-flash", provider=GoogleProvider(client=api))
        await _both(Agent(model, model_settings=settings))
    check_books(tmp_path, fake, admission)


async def test_denial(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    admission.deny_all = True
    async with async_client(tmp_path, admission) as ug:
        provider = OpenAIProvider(openai_client=ug.guard(async_openai(fake)))
        agent = Agent(
            OpenAIChatModel("gpt-4o-mini", provider=provider), model_settings={"max_tokens": 16}
        )
        with pytest.raises(usagegate.BudgetExceeded):
            await agent.run("hi")
    assert fake.seen == []
