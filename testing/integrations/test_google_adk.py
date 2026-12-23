from pathlib import Path

import httpx
import pytest
from common import check_books, tags_of
from google import genai
from google.adk.agents import LlmAgent, ParallelAgent
from google.adk.models.google_llm import Gemini
from google.adk.runners import InMemoryRunner
from google.genai import types
from sdk_harness import FakeAdmission, admission_fixture, anyio_backend_fixture, async_client

import usagegate
from testing.fake_provider import FakeProvider


@pytest.mark.anyio
async def test_parallel_subagents(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    options = types.HttpOptions(
        base_url="http://fake", async_client_args={"transport": fake.async_transport(httpx)}
    )
    config = types.GenerateContentConfig(
        max_output_tokens=16, thinking_config=types.ThinkingConfig(thinking_budget=0)
    )
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(genai.Client(api_key="k", http_options=options))
        agents = [
            LlmAgent(
                name=name,
                model=Gemini(model="gemini-2.5-flash", client=api),
                generate_content_config=config.model_copy(),
            )
            for name in ("left", "right")
        ]
        runner = InMemoryRunner(ParallelAgent(name="both", sub_agents=agents), app_name="a")
        session = await runner.session_service.create_session(app_name="a", user_id="u")
        with usagegate.tags(agent="both"):
            events = [
                e
                async for e in runner.run_async(
                    user_id="u",
                    session_id=session.id,
                    new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
                )
            ]
    assert events
    assert len(fake.seen) == 2
    check_books(tmp_path, fake, admission)
    assert tags_of(tmp_path, "agent") == {"both": 2}
