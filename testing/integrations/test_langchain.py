import operator
from pathlib import Path
from typing import Annotated, Any, TypedDict

import anthropic
import httpx2
import pytest
from common import async_openai, check_books, sync_openai, tags_of
from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from sdk_harness import (
    FakeAdmission,
    admission_fixture,
    anyio_backend_fixture,
    async_client,
    client,
)

import usagegate
from testing.fake_provider import FakeProvider


def chat(api: Any) -> ChatOpenAI:
    return ChatOpenAI(
        model="gpt-4o-mini",
        max_completion_tokens=16,
        api_key="unused",
        root_client=api,
        client=api.chat.completions,
        root_async_client=None,
        async_client=None,
    )


class State(TypedDict):
    done: Annotated[list[str], operator.add]


def test_langchain_calls_and_streams(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        model = chat(ug.guard(sync_openai(fake)))
        assert model.invoke("hi").content
        assert list(model.stream("hi"))
        assert len(model.batch(["a", "b"])) == 2
        vectors = OpenAIEmbeddings(
            model="text-embedding-3-small",
            api_key="unused",
            client=ug.guard(sync_openai(fake)).embeddings,
            async_client=None,
            check_embedding_ctx_length=False,
        )
        assert vectors.embed_query("hi")
    assert len(fake.seen) == 5


@pytest.mark.anyio
async def test_langchain_async(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(async_openai(fake))
        model = ChatOpenAI(
            model="gpt-4o-mini",
            max_completion_tokens=16,
            api_key="unused",
            root_async_client=api,
            async_client=api.chat.completions,
            root_client=None,
            client=None,
        )
        assert (await model.ainvoke("hi")).content
        assert [c async for c in model.astream("hi")]
    check_books(tmp_path, fake, admission)


def test_langchain_anthropic(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    http = httpx2.Client(transport=fake.transport(httpx2))
    with client(tmp_path, admission) as ug:
        api = ug.guard(anthropic.Anthropic(api_key="k", http_client=http))
        model = ChatAnthropic(model="claude-haiku-4-5", max_tokens=16, api_key="unused")
        model.__dict__["_client"] = api  # a cached property: LangChain has no parameter for it
        assert model.invoke("hi").content
        assert list(model.stream("hi"))
    check_books(tmp_path, fake, admission)


def test_langgraph_parallel_nodes_and_resume(tmp_path: Path, admission: FakeAdmission) -> None:
    """A node that finished before a failure is not run again after it, so it is metered once."""
    fake = FakeProvider()
    failures = ["first try"]
    with client(tmp_path, admission) as ug:
        model = chat(ug.guard(sync_openai(fake)))

        def node(name: str) -> Any:
            def run(_: State) -> State:
                if name == "last" and failures:
                    raise RuntimeError(failures.pop())
                with usagegate.tags(step=name):
                    model.invoke("hi")
                return {"done": [name]}

            return run

        graph = StateGraph(State)
        for name in ("first", "left", "right", "last"):
            graph.add_node(name, node(name))
        graph.add_edge(START, "first")
        graph.add_edge("first", "left")
        graph.add_edge("first", "right")
        graph.add_edge(["left", "right"], "last")
        graph.add_edge("last", END)
        app = graph.compile(checkpointer=InMemorySaver())
        thread: Any = {"configurable": {"thread_id": "1"}}
        with pytest.raises(RuntimeError):
            app.invoke({"done": []}, thread)
        assert len(app.invoke(None, thread)["done"]) == 4
    check_books(tmp_path, fake, admission)
    assert tags_of(tmp_path, "step") == {"first": 1, "left": 1, "right": 1, "last": 1}
