from pathlib import Path

import pytest
from common import async_openai, check_books, sync_openai
from llama_index.core.llms import ChatMessage
from llama_index.llms.openai import OpenAI
from sdk_harness import (
    FakeAdmission,
    admission_fixture,
    anyio_backend_fixture,
    async_client,
    client,
)

from testing.fake_provider import FakeProvider

HI = [ChatMessage(role="user", content="hi")]


def test_chat_and_stream(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    with client(tmp_path, admission) as ug:
        api = ug.guard(sync_openai(fake))
        llm = OpenAI(model="gpt-4o-mini", max_tokens=16, api_key="unused", openai_client=api)
        assert llm.chat(HI).message.content
        assert list(llm.stream_chat(HI))
    check_books(tmp_path, fake, admission)


@pytest.mark.anyio
async def test_async(tmp_path: Path, admission: FakeAdmission) -> None:
    fake = FakeProvider()
    async with async_client(tmp_path, admission) as ug:
        api = ug.guard(async_openai(fake))
        llm = OpenAI(model="gpt-4o-mini", max_tokens=16, api_key="unused", async_openai_client=api)
        assert (await llm.achat(HI)).message.content
        assert [c async for c in await llm.astream_chat(HI)]
    check_books(tmp_path, fake, admission)
