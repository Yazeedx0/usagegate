import os
from pathlib import Path

import pytest
from common import check_books, sync_openai, tags_of
from sdk_harness import FakeAdmission, admission_fixture, client

import usagegate
from testing.fake_provider import FakeProvider, Step

# CrewAI reports usage to its vendor unless this is set before it is imported.
os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"
os.environ["CREWAI_TRACING_ENABLED"] = "false"
os.environ["OTEL_SDK_DISABLED"] = "true"

from crewai import LLM, Agent, Crew, Task
from crewai.tools import tool


def guarded_llm(ug: usagegate.Client, fake: FakeProvider) -> LLM:
    llm = LLM(model="openai/gpt-4o-mini", api_key="unused", max_tokens=16)
    llm._client = ug.guard(sync_openai(fake))
    llm._async_client = None
    return llm


@tool("lookup")
def lookup(city: str) -> str:
    """Look up a city."""
    return f"{city} is sunny"


def crew(llm: LLM, *, tasks: int = 1) -> Crew:
    agent = Agent(role="r", goal="g", backstory="b", llm=llm, tools=[lookup], max_retry_limit=0)
    return Crew(
        agents=[agent],
        tasks=[
            Task(description=f"task {i}", expected_output="text", agent=agent) for i in range(tasks)
        ],
    )


def test_crew_with_a_tool_and_two_tasks(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider([Step(tool_calls=(("lookup", '{"city": "Amman"}'),))])
    with client(tmp_path, admission) as ug:
        with usagegate.tags(agent="crew"):
            result = crew(guarded_llm(ug, fake), tasks=2).kickoff()
        assert result.raw
    assert len(fake.seen) == 3
    check_books(tmp_path, fake, admission)
    assert tags_of(tmp_path, "agent") == {"crew": 3}


def test_denied_crew_sends_nothing(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    admission.deny_all = True
    with (
        client(tmp_path, admission) as ug,
        pytest.raises(usagegate.BudgetExceeded),
    ):
        crew(guarded_llm(ug, fake)).kickoff()
    assert not fake.seen
