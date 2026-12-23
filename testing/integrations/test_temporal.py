import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import openai
import pytest
from common import async_openai, facts, tags_of
from sdk_harness import FakeAdmission, admission_fixture, anyio_backend_fixture, async_client
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

import usagegate
from usagegate_core.events import AttemptOutcome, FactKind
from testing.fake_provider import FakeProvider, Step

# A model call belongs in an activity: Temporal repeats activities, never the workflow's own code.
# The SDK client does not retry (max_retries=0), so every retry is one of Temporal's.
RETRY = RetryPolicy(
    initial_interval=timedelta(milliseconds=10),
    maximum_attempts=3,
    non_retryable_error_types=["BudgetExceeded"],
)


class Activities:
    def __init__(self, api: openai.AsyncOpenAI) -> None:
        self.api = api
        self.fail_after_answer = False

    @activity.defn
    async def ask(self, prompt: str) -> str:
        with usagegate.tags(workflow=activity.info().workflow_id or ""):
            answer = await self.api.chat.completions.create(
                model="gpt-4o-mini",
                max_completion_tokens=16,
                messages=[{"role": "user", "content": prompt}],
            )
        if self.fail_after_answer:
            self.fail_after_answer = False
            raise RuntimeError("the worker failed before it reported the answer")
        return answer.choices[0].message.content or ""


@workflow.defn
class Research:
    @workflow.run
    async def run(self, topics: list[str]) -> list[str]:
        return list(
            await asyncio.gather(
                *(
                    workflow.execute_activity(
                        "ask", t, start_to_close_timeout=timedelta(seconds=20), retry_policy=RETRY
                    )
                    for t in topics
                )
            )
        )


@pytest.fixture(name="server")
async def server_fixture(
    anyio_backend: str,  # noqa: ARG001 - decides the event loop of the fixture
) -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_local() as server:
        yield server


async def _run(server: WorkflowEnvironment, activities: Activities, topics: list[str]) -> list[str]:
    async with Worker(
        server.client,
        task_queue="q",
        workflows=[Research],
        activities=[activities.ask],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result: list[str] = await server.client.execute_workflow(
            "Research", topics, id="wf", task_queue="q"
        )
        return result


@pytest.mark.anyio
async def test_parallel_activities_and_their_retries_are_separate_attempts(
    server: WorkflowEnvironment, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider([Step(status=500)])
    async with async_client(tmp_path, admission) as ug:
        activities = Activities(ug.guard(async_openai(fake, max_retries=0)))
        assert len(await _run(server, activities, ["a", "b", "c"])) == 3
    finished = facts(tmp_path, FactKind.ATTEMPT_FINISHED)
    assert len(fake.seen) == len(finished) == 4
    outcomes = [f.outcome for f in finished]
    assert outcomes.count(AttemptOutcome.EXACT) == 3
    assert outcomes.count(AttemptOutcome.UNCERTAIN) == 1  # a 500 may have been billed
    assert tags_of(tmp_path, "workflow")["wf"] == 4


@pytest.mark.anyio
async def test_a_repeated_activity_is_charged_for_each_request(
    server: WorkflowEnvironment, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    async with async_client(tmp_path, admission) as ug:
        activities = Activities(ug.guard(async_openai(fake, max_retries=0)))
        activities.fail_after_answer = True
        await _run(server, activities, ["a"])
    finished = facts(tmp_path, FactKind.ATTEMPT_FINISHED)
    assert len(fake.seen) == 2  # the provider answered twice and bills both answers
    assert [f.outcome for f in finished] == [AttemptOutcome.EXACT] * 2
    assert len({f.intent_id for f in finished}) == 2


@pytest.mark.anyio
async def test_a_denied_activity_fails_the_workflow_without_a_request(
    server: WorkflowEnvironment, tmp_path: Path, admission: FakeAdmission
) -> None:
    fake = FakeProvider()
    admission.deny_all = True
    async with async_client(tmp_path, admission) as ug:
        activities = Activities(ug.guard(async_openai(fake, max_retries=0)))
        with pytest.raises(WorkflowFailureError):
            await _run(server, activities, ["a"])
    assert not fake.seen
    assert len(admission.admissions) == 1  # Temporal did not ask again
