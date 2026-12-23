import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from usagegate_core.providers import (
    StreamClosedError,
    UsageAdapter,
    adapter_for,
    interpret,
    normalize,
)
from usagegate_core.report import ReportError, ReportFact, UsageReport
from usagegate_core.usage import (
    InconsistentUsageError,
    InvalidUsageError,
    UsageNotFinalError,
    UsageRecord,
    UsageStatus,
)

FIXTURES = Path(__file__).parent / "fixtures" / "providers"


def usage_from(protocol: str, api: str) -> Callable[[object], UsageRecord]:
    return lambda response: normalize(adapter_for(protocol, api).respond(response))


chat_completion_usage = usage_from("openai", "chat.completions")
response_usage = usage_from("openai", "responses")
embedding_usage = usage_from("openai", "embeddings")
message_usage = usage_from("anthropic", "messages")
generate_content_usage = usage_from("google", "generate_content")


def chat_stream() -> UsageAdapter:
    return adapter_for("openai", "chat.completions")


def response_stream() -> UsageAdapter:
    return adapter_for("openai", "responses")


def message_stream() -> UsageAdapter:
    return adapter_for("anthropic", "messages")


def generate_content_stream() -> UsageAdapter:
    return adapter_for("google", "generate_content")


def finish(stream: UsageAdapter, *, interrupted: bool = False) -> UsageRecord:
    return interpret(stream.report(interrupted=interrupted))


def fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return data


def assert_matches(record: UsageRecord, expected: dict[str, Any]) -> None:
    assert record.status.value == expected["status"]
    assert dict(record.confirmed) == expected["confirmed"]
    assert record.pricing_attributes() == expected["attributes"]


NON_STREAM: list[tuple[str, Callable[[object], UsageRecord]]] = [
    ("openai_chat.json", chat_completion_usage),
    ("openai_responses.json", response_usage),
    ("openai_embeddings.json", embedding_usage),
    ("anthropic_message.json", message_usage),
    ("gemini_generate.json", generate_content_usage),
]
API_OF = {
    "openai_chat.json": ("openai", "chat.completions"),
    "openai_responses.json": ("openai", "responses"),
    "openai_embeddings.json": ("openai", "embeddings"),
    "anthropic_message.json": ("anthropic", "messages"),
    "gemini_generate.json": ("google", "generate_content"),
}
STREAMS: list[tuple[str, Callable[[], Any]]] = [
    ("openai_chat_stream.json", chat_stream),
    ("anthropic_stream.json", message_stream),
    ("gemini_stream.json", generate_content_stream),
]


@pytest.mark.invariant("U1")
class TestGoldenFixtures:
    @pytest.mark.parametrize(("name", "adapter"), NON_STREAM)
    def test_non_streamed_usage(self, name: str, adapter: Callable[[object], UsageRecord]) -> None:
        data = fixture(name)
        assert_matches(adapter(data["payload"]), data["expected"])

    @pytest.mark.parametrize(("name", "factory"), STREAMS)
    def test_streamed_usage(self, name: str, factory: Callable[[], Any]) -> None:
        data = fixture(name)
        stream = factory()
        for event in data["events"]:
            stream.feed(event)
        end = stream.report().stream
        assert end is not None
        assert end.ended
        assert end.totals
        assert_matches(finish(stream), data["expected"])

    @pytest.mark.parametrize(("name", "adapter"), NON_STREAM)
    def test_leaves_sum_to_provider_totals(
        self, name: str, adapter: Callable[[object], UsageRecord]
    ) -> None:
        payload = fixture(name)["payload"]
        tokens = sum(q for d, q in adapter(payload).confirmed if not d.startswith("tool."))
        assert tokens == PROVIDER_TOTAL[name](payload)


def _anthropic_total(payload: dict[str, Any]) -> int:
    usage = payload["usage"]
    keys = (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
    )
    return sum(int(usage[k]) for k in keys)


PROVIDER_TOTAL: dict[str, Callable[[dict[str, Any]], int]] = {
    "openai_chat.json": lambda p: int(p["usage"]["total_tokens"]),
    "openai_responses.json": lambda p: int(p["usage"]["total_tokens"]),
    "openai_embeddings.json": lambda p: int(p["usage"]["total_tokens"]),
    "anthropic_message.json": _anthropic_total,
    "gemini_generate.json": lambda p: int(p["usageMetadata"]["totalTokenCount"]),
}


class TestSdkContracts:
    """Fixtures are valid instances of the pinned official SDK models (dev-only dependency)."""

    def test_openai(self) -> None:
        from openai.types import CreateEmbeddingResponse  # noqa: PLC0415
        from openai.types.chat import ChatCompletion, ChatCompletionChunk  # noqa: PLC0415
        from openai.types.responses import Response  # noqa: PLC0415

        for name, model, adapter in (
            ("openai_chat.json", ChatCompletion, chat_completion_usage),
            ("openai_responses.json", Response, response_usage),
            ("openai_embeddings.json", CreateEmbeddingResponse, embedding_usage),
        ):
            data = fixture(name)
            sdk_object = model.model_validate(data["payload"])
            assert adapter(sdk_object) == adapter(data["payload"])
        stream = chat_stream()
        for event in fixture("openai_chat_stream.json")["events"]:
            stream.feed(ChatCompletionChunk.model_validate(event))
        assert_matches(finish(stream), fixture("openai_chat_stream.json")["expected"])

    def test_anthropic(self) -> None:
        from anthropic.types import Message, RawMessageStreamEvent  # noqa: PLC0415
        from pydantic import TypeAdapter  # noqa: PLC0415

        data = fixture("anthropic_message.json")
        assert message_usage(Message.model_validate(data["payload"])) == message_usage(
            data["payload"]
        )
        events = TypeAdapter(RawMessageStreamEvent)
        stream = message_stream()
        for event in fixture("anthropic_stream.json")["events"]:
            # The SDK consumes `ping` keep-alives itself; they are not part of its event union.
            stream.feed(event if event["type"] == "ping" else events.validate_python(event))
        assert_matches(finish(stream), fixture("anthropic_stream.json")["expected"])

    def test_gemini_camel_and_snake_case(self) -> None:
        from google.genai.types import GenerateContentResponse  # noqa: PLC0415

        data = fixture("gemini_generate.json")
        sdk_object = GenerateContentResponse.model_validate(data["payload"])
        snake = sdk_object.model_dump(mode="json")
        assert "usage_metadata" in snake
        assert generate_content_usage(sdk_object) == generate_content_usage(data["payload"])
        stream = generate_content_stream()
        for event in fixture("gemini_stream.json")["events"]:
            stream.feed(GenerateContentResponse.model_validate(event))
        assert_matches(finish(stream), fixture("gemini_stream.json")["expected"])


@pytest.mark.invariant("U1")
class TestOverlapsAndInconsistency:
    def test_cached_tokens_exceeding_prompt_are_rejected_not_clamped(self) -> None:
        payload = {
            "model": "m",
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": 11},
            },
        }
        with pytest.raises(InconsistentUsageError):
            chat_completion_usage(payload)

    def test_reasoning_exceeding_output_is_rejected(self) -> None:
        payload = {
            "model": "m",
            "usage": {
                "input_tokens": 1,
                "output_tokens": 5,
                "output_tokens_details": {"thinking_tokens": 6},
            },
        }
        with pytest.raises(InconsistentUsageError):
            message_usage(payload)

    def test_gemini_cached_exceeding_prompt_is_rejected(self) -> None:
        with pytest.raises(InconsistentUsageError):
            generate_content_usage(
                {"usageMetadata": {"promptTokenCount": 5, "cachedContentTokenCount": 6}}
            )

    def test_ttl_split_must_sum_to_cache_writes(self) -> None:
        payload = {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 0,
                "input_tokens_details": {
                    "cached_tokens": 0,
                    "cache_write_tokens": 10,
                    "cache_write_tokens_details": {"ttl_30m_tokens": 3, "ttl_12h_tokens": 3},
                },
            }
        }
        with pytest.raises(InconsistentUsageError):
            response_usage(payload)

    @pytest.mark.parametrize("bad", [-1, 1.5, "3", True, 2**63])
    def test_invalid_counts_are_rejected(self, bad: object) -> None:
        with pytest.raises(InvalidUsageError):
            chat_completion_usage({"usage": {"prompt_tokens": bad, "completion_tokens": 1}})

    def test_extremely_large_counts_are_exact(self) -> None:
        big = 2**62
        record = message_usage(
            {
                "usage": {
                    "input_tokens": big,
                    "output_tokens": big,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                }
            }
        )
        assert record.quantity("input.text") == big

    @given(
        cached=st.integers(0, 10**9),
        written=st.integers(0, 10**9),
        audio=st.integers(0, 10**9),
        rest=st.integers(0, 10**9),
        reasoning=st.integers(0, 10**9),
        text_out=st.integers(0, 10**9),
    )
    def test_openai_chat_leaves_partition_totals(
        self, cached: int, written: int, audio: int, rest: int, reasoning: int, text_out: int
    ) -> None:
        prompt = cached + written + audio + rest
        completion = reasoning + text_out
        record = chat_completion_usage(
            {
                "usage": {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "prompt_tokens_details": {
                        "cached_tokens": cached,
                        "cache_write_tokens": written,
                        "audio_tokens": audio,
                    },
                    "completion_tokens_details": {"reasoning_tokens": reasoning},
                }
            }
        )
        confirmed = dict(record.confirmed)
        assert sum(q for d, q in confirmed.items() if d.startswith("input.")) == prompt
        assert sum(q for d, q in confirmed.items() if d.startswith("output.")) == completion
        assert confirmed["input.text"] == rest


@pytest.mark.invariant("U2")
class TestUnknownIsNeverZero:
    @pytest.mark.parametrize(
        ("adapter", "payload"),
        [
            (chat_completion_usage, {"model": "m"}),
            (response_usage, {"model": "m", "status": "in_progress"}),
            (message_usage, {"model": "m"}),
            (generate_content_usage, {"modelVersion": "m"}),
        ],
    )
    def test_absent_usage_is_missing(
        self, adapter: Callable[[object], UsageRecord], payload: dict[str, Any]
    ) -> None:
        record = adapter(payload)
        assert record.status is UsageStatus.MISSING
        assert record.confirmed == ()
        assert record.unknown
        with pytest.raises(UsageNotFinalError):
            record.billable()
        assert record.lower_bound_billable().quantities == ()

    def test_explicit_zero_usage_is_confirmed_zero(self) -> None:
        record = message_usage(
            {
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                }
            }
        )
        assert record.status is UsageStatus.COMPLETE
        assert record.quantity("input.text") == 0
        assert record.quantity("input.audio") is None  # not reported ≠ zero
        assert record.notes == ()

    def test_absent_optional_sub_counters_are_noted(self) -> None:
        record = message_usage({"usage": {"input_tokens": 5, "output_tokens": 1}})
        assert any("cache counters not reported" in note for note in record.notes)
        chat = chat_completion_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 1}})
        assert any("breakdown absent" in note for note in chat.notes)

    def test_record_rejects_contradictory_status(self) -> None:
        with pytest.raises(InvalidUsageError):
            UsageRecord(
                provider="p",
                api="a",
                model=None,
                status=UsageStatus.COMPLETE,
                unknown=("input.text",),
                source="t",
            )
        with pytest.raises(InvalidUsageError):
            UsageRecord(
                provider="p",
                api="a",
                model=None,
                status=UsageStatus.MISSING,
                confirmed=(("input.text", 1),),
                source="t",
            )
        with pytest.raises(InvalidUsageError):
            UsageRecord(provider="p", api="a", model=None, status=UsageStatus.PARTIAL, source="t")
        with pytest.raises(InvalidUsageError):
            UsageRecord(
                provider="p",
                api="a",
                model=None,
                status=UsageStatus.COMPLETE,
                confirmed=(("bogus", 1),),
                source="t",
            )


@pytest.mark.invariant("U2", "U3")
class TestStreamingStateMachines:
    def test_openai_stream_without_include_usage_is_missing(self) -> None:
        stream = chat_stream()
        for event in fixture("openai_chat_stream.json")["events"][:-1]:
            stream.feed(event)
        record = finish(stream)
        assert record.status is UsageStatus.MISSING
        assert record.notes == ("no usage",)

    def test_openai_interrupted_stream_is_missing_not_zero(self) -> None:
        stream = chat_stream()
        stream.feed(fixture("openai_chat_stream.json")["events"][0])
        record = finish(stream, interrupted=True)
        assert record.status is UsageStatus.MISSING
        assert record.source == "stream:interrupted"

    def test_anthropic_cumulative_deltas_replace(self) -> None:
        stream = message_stream()
        start, *_ = fixture("anthropic_stream.json")["events"]
        stream.feed(start)
        for output in (5, 9, 14):
            stream.feed(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": None},
                    "usage": {"output_tokens": output},
                }
            )
            stream.feed(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": None},
                    "usage": {"output_tokens": output},
                }
            )
        stream.feed({"type": "message_stop"})
        assert finish(stream).quantity("output.text") == 14

    def test_anthropic_interrupted_stream_reports_lower_bounds(self) -> None:
        stream = message_stream()
        stream.feed(fixture("anthropic_stream.json")["events"][0])
        stream.feed({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 40}})
        record = finish(stream, interrupted=True)
        assert record.status is UsageStatus.PARTIAL
        assert dict(record.lower_bounds) == {"input.text": 472, "output.text": 40}
        assert dict(record.lower_bound_billable().quantities) == {
            "input.text": 472,
            "output.text": 40,
        }
        with pytest.raises(UsageNotFinalError):
            record.billable()

    def test_provider_error_event_prevents_complete(self) -> None:
        stream = message_stream()
        stream.feed(fixture("anthropic_stream.json")["events"][0])
        stream.feed({"type": "error", "error": {"type": "overloaded_error", "message": "[s]"}})
        stream.feed({"type": "message_stop"})
        record = finish(stream)
        assert record.status is UsageStatus.PARTIAL
        end = stream.report().stream
        assert end is not None
        assert end.errored

    def test_gemini_snapshot_is_not_summed_and_unfinished_is_partial(self) -> None:
        stream = generate_content_stream()
        for event in fixture("gemini_stream.json")["events"][:2]:
            stream.feed(event)
            stream.feed(event)  # duplicate delivery
        record = finish(stream, interrupted=True)
        assert record.status is UsageStatus.PARTIAL
        assert dict(record.lower_bounds) == {"input.text": 40, "output.text": 9}

    def test_responses_stream_dedupes_by_sequence_number(self) -> None:
        payload = fixture("openai_responses.json")["payload"]
        stream = response_stream()
        stream.feed(
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": {**payload, "usage": None, "status": "in_progress"},
            }
        )
        stream.feed({"type": "response.output_text.delta", "sequence_number": 1, "delta": "[s]"})
        stream.feed({"type": "response.output_text.delta", "sequence_number": 1, "delta": "[s]"})
        stream.feed({"type": "response.completed", "sequence_number": 2, "response": payload})
        record = finish(stream)
        assert_matches(record, fixture("openai_responses.json")["expected"])

    def test_responses_stream_cut_before_terminal_event_is_missing(self) -> None:
        stream = response_stream()
        stream.feed(
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": {"model": "m", "usage": None},
            }
        )
        assert finish(stream, interrupted=True).status is UsageStatus.MISSING

    def test_malformed_events_never_raise_into_the_caller(self) -> None:
        for factory in (
            chat_stream,
            message_stream,
            generate_content_stream,
            response_stream,
        ):
            stream = factory()
            stream.feed(object())
            stream.feed({"type": "message_start", "message": {"usage": {"input_tokens": -5}}})
            assert finish(stream).status is UsageStatus.MISSING

    def test_empty_stream_is_missing_and_finish_is_idempotent(self) -> None:
        stream = message_stream()
        first = stream.report()
        assert interpret(first).status is UsageStatus.MISSING
        assert stream.report(interrupted=True) is first
        with pytest.raises(StreamClosedError):
            stream.feed({"type": "ping"})

    @given(
        outputs=st.lists(st.integers(1, 10**6), min_size=1, max_size=30).map(sorted),
        duplicate=st.lists(st.booleans(), min_size=30, max_size=30),
        stop=st.booleans(),
    )
    def test_anthropic_outcome_depends_only_on_last_cumulative_value(
        self, outputs: list[int], duplicate: list[bool], stop: bool
    ) -> None:
        stream = message_stream()
        stream.feed(fixture("anthropic_stream.json")["events"][0])
        for value, repeat in zip(outputs, duplicate, strict=False):
            for _ in range(2 if repeat else 1):
                stream.feed(
                    {"type": "message_delta", "delta": {}, "usage": {"output_tokens": value}}
                )
        if stop:
            stream.feed({"type": "message_stop"})
        record = finish(stream, interrupted=not stop)
        observed = (
            record.quantity("output.text") if stop else dict(record.lower_bounds)["output.text"]
        )
        assert observed == outputs[-1]
        assert record.status is (UsageStatus.COMPLETE if stop else UsageStatus.PARTIAL)

    @given(cut=st.integers(0, 6))
    def test_any_prefix_of_a_stream_is_never_complete_unless_final(self, cut: int) -> None:
        events = fixture("anthropic_stream.json")["events"]
        stream = message_stream()
        for event in events[:cut]:
            stream.feed(event)
        record = finish(stream, interrupted=True)
        assert record.status is not UsageStatus.COMPLETE
        final = fixture("anthropic_stream.json")["expected"]["confirmed"]
        for dimension, quantity in record.lower_bounds:
            assert quantity <= final[dimension]


def report_fact(report: UsageReport) -> ReportFact:
    return ReportFact(
        report=report,
        model_requested="m",
        requested=frozenset({("service_tier", "auto")}),
        occurred_at=datetime(2026, 12, 22, tzinfo=UTC),
        sdk="usagegate-test 1.0.0",
    )


@pytest.mark.invariant("U1", "U2")
class TestUsageReports:
    @pytest.mark.parametrize("name", [name for name, _ in NON_STREAM])
    def test_reports_interpret_alike_after_a_round_trip(self, name: str) -> None:
        protocol, api = API_OF[name]
        report = adapter_for(protocol, api).respond(fixture(name)["payload"])
        data = json.loads(json.dumps(report_fact(report).to_json_dict()))
        assert ReportFact.from_json_dict(data) == report_fact(report)
        assert_matches(normalize(ReportFact.from_json_dict(data).report), fixture(name)["expected"])

    def test_nothing_but_counters_leaves_the_process(self) -> None:
        secret = "SECRET CONTENT"
        usage = {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "note": secret,
            secret: 3,
            "service_tier": secret,
            "cost": {"request_cost": 0.005, "text": secret, "list": [secret, {"x": secret}]},
        }
        body = {
            "model": "m",
            "service_tier": secret,
            "status": secret,
            "choices": [{"message": {"content": secret}, "finish_reason": "stop"}],
            "output": [{"type": secret, "content": secret}],
            "usage": usage,
        }
        for protocol, api in (("openai", "chat.completions"), ("openai", "responses")):
            whole = adapter_for(protocol, api).respond(body)
            stream = adapter_for(protocol, api)
            stream.feed(body)
            stream.feed({"type": "response.completed", "response": body})
            for report in (whole, stream.report()):
                assert "SECRET" not in json.dumps(report_fact(report).to_json_dict())
        assert whole.usage is not None
        assert whole.usage["cost"] == {"request_cost": "0.005", "text": "", "list": ["", {"x": ""}]}
        assert whole.usage["unrecognized"] == 1

    @pytest.mark.parametrize(
        "change",
        [
            {"v": 2},
            {"prompt": "SECRET"},
            {"usage": {"note": "SECRET"}},
            {"usage": {"SECRET key": 1}},
            {"usage": {"service_tier": "SECRET text"}},
            {"usage": {"n": None}},
            {"usage": {"n": 0.5}},
            {"usage": {"a": {"b": {"c": {"d": {"e": 1}}}}}},
            {"usage": {f"n{i}": 1 for i in range(200)}},
            {"usage": "SECRET"},
            {"service_tier": "SECRET text"},
            {"status": "SECRET text"},
            {"items": {"SECRET text": 1}},
            {"items": {"message": 0}},
            {"items": ["SECRET"]},
            {"unreadable": -1},
            {"stream": {"interrupted": False}},
            {"stream": {"interrupted": 0, "errored": 0, "ended": 1, "totals": 1}},
            {"requested": {"user": "SECRET"}},
            {"ignored": ["SECRET key"]},
            {"batch": None},
            {"occurred_at": "SECRET"},
            {"occurred_at": "2026-12-22T00:00:00"},
            {"sdk": ""},
            {"model_requested": None},
        ],
    )
    def test_the_server_refuses_anything_else_without_repeating_it(
        self, change: dict[str, Any]
    ) -> None:
        report = adapter_for("openai", "chat.completions").respond({"usage": {"n": 1}})
        data = {**report_fact(report).to_json_dict(), **change}
        with pytest.raises(ReportError) as raised:
            ReportFact.from_json_dict(data)
        assert "SECRET" not in str(raised.value)

    def test_every_field_is_required(self) -> None:
        report = adapter_for("openai", "chat.completions").respond({"usage": {"n": 1}})
        for field in report_fact(report).to_json_dict():
            data = report_fact(report).to_json_dict()
            del data[field]
            with pytest.raises(ReportError):
                ReportFact.from_json_dict(data)

    def test_usage_of_an_implausible_size_is_missing_not_truncated(self) -> None:
        usage = {"prompt_tokens": 1, "completion_tokens": 1, **{f"n{i}": 1 for i in range(200)}}
        report = adapter_for("openai", "chat.completions").respond({"usage": usage})
        assert (report.usage, report.unreadable) == (None, 1)
        assert normalize(report).status is UsageStatus.MISSING


@pytest.mark.invariant("U2", "U3")
class TestCompatibleProviders:
    def test_a_running_total_in_every_chunk_is_final_only_at_the_end(self) -> None:
        """Perplexity, xAI and vLLM can repeat usage in every chunk."""

        def chunk(tokens: int, reason: str | None = None) -> dict[str, Any]:
            return {
                "model": "m",
                "choices": [{"delta": {"content": "x"}, "finish_reason": reason}],
                "usage": {"prompt_tokens": 10, "completion_tokens": tokens},
            }

        cut = chat_stream()
        cut.feed(chunk(1))
        cut.feed(chunk(2))
        record = finish(cut, interrupted=True)
        assert record.status is UsageStatus.PARTIAL
        assert dict(record.lower_bounds) == {"input.text": 10, "output.text": 2}
        whole = chat_stream()
        for event in (chunk(1), chunk(2), chunk(3, "stop")):
            whole.feed(event)
        assert finish(whole).quantity("output.text") == 3

    def test_an_error_inside_the_stream_prevents_final_usage(self) -> None:
        stream = chat_stream()
        stream.feed({"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        stream.feed({"choices": [], "error": {"message": "overloaded"}})
        assert finish(stream).status is UsageStatus.PARTIAL

    @pytest.mark.parametrize("kind", ["shell_call", "something_new_call"])
    def test_a_call_with_an_unknown_price_is_not_taken_for_free(self, kind: str) -> None:
        body = {
            "status": "completed",
            "output": [{"type": "function_call"}, {"type": kind}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        record = response_usage(body)
        assert record.status is UsageStatus.PARTIAL
        assert kind in " ".join(record.notes)
        body["output"] = [{"type": "function_call"}, {"type": "message"}, {"type": "mcp_call"}]
        assert response_usage(body).status is UsageStatus.COMPLETE
