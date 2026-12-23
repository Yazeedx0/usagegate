import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import openai
import pytest
from sdk_harness import FakeAdmission, admission_fixture, client, spool_facts  # noqa: F401

from usagegate import Bound
from usagegate_core.events import AttemptOutcome, UsageFact

# Endpoints other than the native APIs of OpenAI, Anthropic and Google, through the official SDK
# each of them documents. The usage objects have the shape of the provider's own documentation or
# API reference (read 2026-12-22). No request leaves the process, so this shows that the
# integration reads such responses, not that the provider sends them.

DETAILS = {
    "prompt_tokens_details": {"cached_tokens": 40},
    "completion_tokens_details": {"reasoning_tokens": 5},
}
PLAIN = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
READ = {"input.text": 60, "input.cache_read.text": 40, "output.text": 15, "output.reasoning": 5}

EXACT: dict[str, tuple[str, dict[str, Any], dict[str, int]]] = {
    "azure": ("gpt-4o-mini", PLAIN | DETAILS, READ),
    "openrouter": (
        "openai/gpt-4o-mini",
        PLAIN
        | DETAILS
        | {"cost": 1, "is_byok": False, "cost_details": {"upstream_inference_cost": 0.00002}},
        READ,
    ),
    "groq": (
        "llama-3.3-70b-versatile",
        PLAIN | {"queue_time": 0.02, "prompt_time": 0.01, "total_time": 0.4},
        {"input.text": 100, "output.text": 20},
    ),
    "deepseek": (
        "deepseek-chat",
        PLAIN | DETAILS | {"prompt_cache_hit_tokens": 40, "prompt_cache_miss_tokens": 60},
        READ,
    ),
    "mistral": ("mistral-small-latest", PLAIN, {"input.text": 100, "output.text": 20}),
    "xai": (
        "grok-4",
        {
            **DETAILS,
            "prompt_tokens": 100,
            "completion_tokens": 15,  # reasoning is reported beside it
            "total_tokens": 120,
            "num_sources_used": 0,
            "cost_in_usd_ticks": 8918500,
        },
        READ,
    ),
    "cohere": ("command-a-03-2025", PLAIN, {"input.text": 100, "output.text": 20}),
    "togetherai": ("m", PLAIN, {"input.text": 100, "output.text": 20}),
    "fireworks-ai": (
        "m",
        PLAIN | {"prompt_tokens_details": {"cached_tokens": 40}},
        {"input.text": 60, "input.cache_read.text": 40, "output.text": 20},
    ),
    "cerebras": ("m", PLAIN | DETAILS, READ),
    "huggingface": ("m", PLAIN, {"input.text": 100, "output.text": 20}),
    "ollama": ("llama3.2", PLAIN, {"input.text": 100, "output.text": 20}),
    "vllm": ("m", PLAIN | {"prompt_tokens_details": None}, {"input.text": 100, "output.text": 20}),
}
# Something in these is charged on top of the tokens, or may be.
OPEN: dict[str, dict[str, Any]] = {
    "perplexity": PLAIN
    | {
        "search_context_size": "low",
        "cost": {"input_tokens_cost": 0.0001, "request_cost": 0.005, "total_cost": 0.0053},
    },
    "xai": PLAIN | {"num_sources_used": 3, "cost_in_usd_ticks": 9},
    "openrouter": PLAIN | {"server_tool_use": {"web_search_requests": 2}},
    "deepseek": PLAIN | {"some_new_tokens": 7},
}


def _chat(model: str, usage: Mapping[str, Any]) -> httpx2.Client:
    base = {"id": "c", "created": 1, "model": model}

    def answer(request: httpx2.Request) -> httpx2.Response:
        if not json.loads(request.content).get("stream"):
            message = {"role": "assistant", "content": "ok"}
            choice = {"index": 0, "finish_reason": "stop", "message": message}
            body = {**base, "object": "chat.completion", "choices": [choice], "usage": usage}
            return httpx2.Response(200, json=body)
        delta = {"index": 0, "finish_reason": "stop", "delta": {"content": "ok"}}
        chunks = [
            {**base, "object": "chat.completion.chunk", "choices": [delta]},
            {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage},
        ]
        lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
        headers = {"content-type": "text/event-stream"}
        return httpx2.Response(200, headers=headers, text="".join(lines) + "data: [DONE]\n\n")

    return httpx2.Client(transport=httpx2.MockTransport(answer))


def _sdk(provider: str, http: httpx2.Client) -> openai.OpenAI:
    if provider == "azure":
        return openai.AzureOpenAI(
            api_key="k", azure_endpoint="http://fake", api_version="v", http_client=http
        )
    return openai.OpenAI(api_key="k", base_url="http://fake/v1", http_client=http)


def _run(
    provider: str,
    model: str,
    usage: Mapping[str, Any],
    tmp_path: Path,
    admission: FakeAdmission,
    *,
    stream: bool,
) -> tuple[AttemptOutcome | None, UsageFact]:
    request: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 50,
        "bound": Bound.manual(
            nano=5_000_000, provider=provider, api="chat.completions", model=model
        ),
    }
    api = _sdk(provider, _chat(model, usage))
    with client(tmp_path, admission) as ug:
        calls = ug.provider(provider)
        if stream:
            with calls.chat_stream(api, **request) as events:
                assert list(events)
        else:
            assert calls.chat(api, **request).choices[0].message.content == "ok"
    (fact,) = [f for f in spool_facts(tmp_path / "spool") if f.outcome is not None]
    assert fact.usage is not None
    assert fact.usage.provider == provider
    return fact.outcome, fact.usage


@pytest.mark.parametrize("stream", [False, True], ids=["response", "stream"])
@pytest.mark.parametrize("provider", EXACT)
def test_documented_usage_is_read_completely(
    provider: str, stream: bool, tmp_path: Path, admission: FakeAdmission
) -> None:
    model, usage, expected = EXACT[provider]
    outcome, fact = _run(provider, model, usage, tmp_path, admission, stream=stream)
    assert outcome is AttemptOutcome.EXACT
    assert {name: n for name, n in fact.confirmed if n} == expected


@pytest.mark.parametrize("stream", [False, True], ids=["response", "stream"])
@pytest.mark.parametrize("provider", OPEN)
def test_other_charges_keep_the_usage_open(
    provider: str, stream: bool, tmp_path: Path, admission: FakeAdmission
) -> None:
    outcome, fact = _run(provider, "m", OPEN[provider], tmp_path, admission, stream=stream)
    assert outcome is AttemptOutcome.LOWER_BOUND
    assert fact.confirmed == ()
    assert dict(fact.lower_bounds)["input.text"] == 100


@pytest.mark.parametrize("provider", ["amazon-bedrock", "google-vertex-anthropic"])
def test_anthropic_models_of_cloud_platforms(
    provider: str, tmp_path: Path, admission: FakeAdmission
) -> None:
    model = {
        "amazon-bedrock": "anthropic.claude-haiku-4-5-20251001-v1:0",
        "google-vertex-anthropic": "claude-haiku-4-5@20251001",
    }[provider]
    usage = {
        "input_tokens": 60,
        "output_tokens": 20,
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 0,
    }
    message = {
        "id": "msg",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": usage,
    }
    paths: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        return httpx2.Response(200, json=message)

    http = httpx2.Client(transport=httpx2.MockTransport(answer))
    api: Any
    if provider == "amazon-bedrock":
        api = anthropic.AnthropicBedrock(
            aws_access_key="k", aws_secret_key="s", aws_region="us-east-1", http_client=http
        )
    else:
        api = anthropic.AnthropicVertex(
            project_id="p", region="global", access_token="t", http_client=http
        )
    bound = Bound.manual(nano=5_000_000, provider=provider, api="messages", model=model)
    with client(tmp_path, admission) as ug:
        ug.provider(provider).messages(
            api,
            bound=bound,
            model=model,
            max_tokens=50,
            messages=[{"role": "user", "content": "hi"}],
        )
    assert len(paths) == 1
    assert "claude-haiku-4-5" in paths[0], "the platform's own route"
    (fact,) = [f for f in spool_facts(tmp_path / "spool") if f.outcome is not None]
    assert fact.outcome is AttemptOutcome.EXACT
    assert fact.usage is not None
    assert {k: n for k, n in fact.usage.confirmed if n} == {
        "input.text": 60,
        "input.cache_read.text": 40,
        "output.text": 20,
    }
