from pathlib import Path

import pytest
from agents import (
    Agent,
    ModelSettings,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    RunConfig,
    Runner,
    function_tool,
)
from common import async_openai, check_books, tags_of
from sdk_harness import FakeAdmission, admission_fixture, anyio_backend_fixture, async_client

import usagegate
from testing.fake_provider import FakeProvider, Step

pytestmark = pytest.mark.anyio
SETTINGS = ModelSettings(max_tokens=16)
QUIET = RunConfig(tracing_disabled=True)


async def test_every_turn_and_subagent_is_metered_once(
    tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider(
        [
            Step(tool_calls=(("weather", '{"city":"a"}'), ("weather", '{"city":"b"}'))),
            Step(),
            Step(),
        ]
    )
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(async_openai(fake))

        @function_tool
        def weather(city: str) -> str:
            return f"sunny in {city}"

        model = OpenAIChatCompletionsModel("gpt-4o-mini", openai_client=api)
        main = Agent(name="main", model=model, model_settings=SETTINGS, tools=[weather])
        helper = Agent(name="helper", model=model, model_settings=SETTINGS)
        with usagegate.tags(agent="main"):
            assert (await Runner.run(main, "hi", run_config=QUIET)).final_output
            with usagegate.tags(agent="helper"):
                await Runner.run(helper, "hi", run_config=QUIET)
    assert len(fake.seen) == 3
    check_books(tmp_path, fake, admission)
    assert tags_of(tmp_path, "agent") == {"main": 2, "helper": 1}


async def test_responses_and_streams(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(async_openai(fake))
        for model in (
            OpenAIResponsesModel("gpt-4o-mini", openai_client=api),
            OpenAIChatCompletionsModel("gpt-4o-mini", openai_client=api),
        ):
            agent = Agent(name="a", model=model, model_settings=SETTINGS)
            await Runner.run(agent, "hi", run_config=QUIET)
            result = Runner.run_streamed(agent, "hi", run_config=QUIET)
            assert [e async for e in result.stream_events()]
    assert len(fake.seen) == 4
    check_books(tmp_path, fake, admission)


async def test_a_denied_turn_stops_the_run(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    admission.deny_all = True
    async with async_client(tmp_path, admission) as ug:
        model = OpenAIChatCompletionsModel(
            "gpt-4o-mini", openai_client=ug.guard(async_openai(fake))
        )
        agent = Agent(name="a", model=model, model_settings=SETTINGS)
        with pytest.raises(usagegate.BudgetExceeded):
            await Runner.run(agent, "hi", run_config=QUIET)
    assert fake.seen == []
