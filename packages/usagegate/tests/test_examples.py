import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import anthropic
import httpx
import httpx2
import openai
from google import genai
from google.genai import types
from sdk_harness import FakeAdmission, async_client, by_kind, client, spool_facts
from testing.fake_provider import FakeProvider

# Every example's main() runs against the fake provider and the in-memory admission API, so
# the documented code is executed in CI (the __main__ blocks need real credentials).

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def oai(fake: FakeProvider) -> openai.OpenAI:
    return openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )


def test_openai_chat(tmp_path: Path) -> None:
    with client(tmp_path, FakeAdmission()) as ug:
        assert load("openai_chat").main(ug, oai(FakeProvider())) == "ok"
    with client(tmp_path / "d", FakeAdmission(deny_all=True)) as ug:
        assert load("openai_chat").main(ug, oai(FakeProvider())).startswith("denied")


def test_anthropic_stream(tmp_path: Path) -> None:
    fake = FakeProvider()
    sdk = anthropic.Anthropic(
        api_key="k",
        base_url="http://fake",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )
    with client(tmp_path, FakeAdmission()) as ug:
        assert load("anthropic_stream").main(ug, sdk) > 0
    assert by_kind(spool_facts(tmp_path / "spool"))[-2] == "attempt_finished:exact"


def test_gemini_async(tmp_path: Path) -> None:
    fake = FakeProvider()
    sdk = genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            base_url="http://fake", async_client_args={"transport": fake.async_transport(httpx)}
        ),
    )

    async def run() -> str:
        ug = async_client(tmp_path, FakeAdmission())
        try:
            result: str = await load("gemini_async").main(ug, sdk)
            return result
        finally:
            await ug.aclose()

    assert asyncio.run(run()) == "ok"


def test_compatible_provider(tmp_path: Path) -> None:
    with client(tmp_path, FakeAdmission()) as ug:
        result = load("compatible_provider").main(ug, oai(FakeProvider()), oai(FakeProvider()))
    assert result == ("ok", "ok")
    providers = {f.usage.provider for f in spool_facts(tmp_path / "spool") if f.usage}
    assert providers == {"groq", "vllm"}


def test_core_reserve(tmp_path: Path) -> None:
    with client(tmp_path, FakeAdmission()) as ug:
        assert load("core_reserve").main(ug, oai(FakeProvider())) > 0
