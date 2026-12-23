import builtins
import copy
import json
import math
import socket
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Any

import pricing_oracle as oracle
import pytest
from catalog_fixtures import T0, catalog, rule
from hypothesis import given
from hypothesis import strategies as st

from usagegate_core.bounds import (
    Aspect,
    BoundProfile,
    BoundProfileError,
    BoundQuality,
    CostEnvelope,
    ProfileStatus,
    RequestShapeError,
    UnboundedRequestError,
    bound_measurement,
    builtin_profiles,
    compile_envelope,
    measure_request,
    profiles_from,
    quote_bound,
)
from usagegate_core.measurement import Feature, MeasurementError, RequestMeasurement
from usagegate_core.money import format_decimal
from usagegate_core.pricing import CatalogStack, ModelEntry, builtin_catalog, dumps_catalog
from usagegate_core.pricing.attributes import BUILTIN_ATTRIBUTES

AT = datetime(2026, 12, 20, 12, tzinfo=UTC)
DIMS = (
    "input.text",
    "input.cache_read.text",
    "input.cache_write.text",
    "input.cache_write_5m.text",
    "input.cache_write_1h.text",
    "output.text",
    "output.reasoning",
)
PRICES = {
    "input.text": "3",
    "input.cache_read.text": "0.3",
    "input.cache_write.text": "3.75",
    "input.cache_write_5m.text": "3.75",
    "input.cache_write_1h.text": "6",
    "output.text": "15",
    "output.reasoning": "15",
}


def priced_stack(*, tiers: bool = False, cheap_tier: bool = False) -> CatalogStack:
    """Builtin (upstream-unverified) plus an organization override owning every dimension."""

    def rules(*, org: bool) -> list[Any]:
        result = []
        for dim, price in PRICES.items():
            # Priority traffic is priced explicitly at a premium, with its own tiers.
            for when, scale in (({}, 1), ({"service_tier": "priority"}, 2)):
                base = Fraction(price) * scale
                tier_price = "1" if cheap_tier else format_decimal(base * 2)
                suffix = "-priority" if when else ""
                result.append(
                    rule(
                        f"{'org' if org else 'b'}-{dim}{suffix}",
                        dim,
                        format_decimal(base),
                        provider="anthropic",
                        model="m1",
                        when=when,
                        tiers=[(200_000, tier_price)] if tiers else (),
                        tier_basis=("input.",) if tiers else (),
                        organization=org,
                    )
                )
        return result

    models = [ModelEntry(provider="anthropic", model="m1", context_window=200_000)]
    return CatalogStack(
        catalog(rules(org=False), models=models),
        catalog(rules(org=True), models=models, organization="acme"),
    )


def verified(aspect: Aspect, **extra: Any) -> BoundProfile:
    return BoundProfile(
        profile_id=f"test.{aspect.value}",
        provider="anthropic",
        api="messages",
        model_prefix="",
        aspect=aspect,
        status=ProfileStatus.VERIFIED,
        method="synthetic verified profile for tests",
        doc_refs=("https://example.test/doc",),
        experiment_ids=("X-test",),
        verified_at=T0,
        expires_at=AT + timedelta(days=30),
        **extra,
    )


VERIFIED_PROFILES = profiles_from(
    [
        verified(
            Aspect.TEXT_INPUT, per_request_tokens=16, per_message_tokens=8, per_tool_tokens=512
        ),
        verified(Aspect.OUTPUT_CAP, cap_includes_reasoning=True),
        verified(Aspect.CACHE_PRICING),
    ]
)


def request(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model": "m1",
        "max_tokens": 1_000,
        "messages": [{"role": "user", "content": "hello wörld"}],
    }
    return {**base, **overrides}


class TestProfiles:
    def test_verified_requires_documentation_and_experiments(self) -> None:
        with pytest.raises(BoundProfileError, match="experiment_ids"):
            BoundProfile(
                profile_id="x",
                provider="anthropic",
                api="messages",
                model_prefix="",
                aspect=Aspect.TEXT_INPUT,
                status=ProfileStatus.VERIFIED,
                method="m",
                doc_refs=("https://doc",),
                verified_at=T0,
                expires_at=AT,
            )

    def test_expired_verification_is_provisional(self) -> None:
        profile = verified(Aspect.TEXT_INPUT)
        assert profile.effective_status(AT) is ProfileStatus.VERIFIED
        assert profile.effective_status(AT + timedelta(days=31)) is ProfileStatus.PROVISIONAL

    def test_builtin_registry_claims_no_verification(self) -> None:
        registry = builtin_profiles()
        assert registry.profiles
        assert {p.status for p in registry.profiles} == {ProfileStatus.PROVISIONAL}


class TestRequestShapes:
    def test_text_bytes_count_utf8_and_are_conservative(self) -> None:
        shape = measure_request("anthropic", "messages", request())
        assert shape.text_bytes == len(b"user") + len("hello wörld".encode())

    @pytest.mark.parametrize(
        ("provider", "api", "params", "aspect"),
        [
            (
                "openai",
                "chat.completions",
                {
                    "model": "m",
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "image_url", "image_url": {"url": "x"}}],
                        }
                    ],
                },
                "multimodal_input",
            ),
            (
                "openai",
                "chat.completions",
                {"model": "m", "messages": [], "web_search_options": {}},
                "server_tools",
            ),
            (
                "openai",
                "responses",
                {"model": "m", "input": "hi", "previous_response_id": "resp_1"},
                "server_context",
            ),
            (
                "openai",
                "responses",
                {"model": "m", "input": "hi", "tools": [{"type": "web_search"}]},
                "server_tools",
            ),
            (
                "anthropic",
                "messages",
                {
                    "model": "m",
                    "max_tokens": 5,
                    "messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}],
                },
                "multimodal_input",
            ),
            (
                "anthropic",
                "messages",
                {
                    "model": "m",
                    "max_tokens": 5,
                    "messages": [],
                    "tools": [{"type": "web_search_20250305", "name": "web_search"}],
                },
                "server_tools",
            ),
            (
                "google",
                "generate_content",
                {"model": "m", "contents": [{"parts": [{"inline_data": {"data": "x"}}]}]},
                "multimodal_input",
            ),
            (
                "google",
                "generate_content",
                {"model": "m", "contents": [], "config": {"tools": [{"google_search": {}}]}},
                "server_tools",
            ),
        ],
    )
    def test_unboundable_aspects_are_reported(
        self, provider: str, api: str, params: dict[str, Any], aspect: str
    ) -> None:
        assert aspect in measure_request(provider, api, params).unsupported

    @given(
        st.recursive(
            st.none() | st.booleans() | st.integers() | st.text(),
            lambda inner: st.lists(inner) | st.dictionaries(st.text(), inner),
            max_leaves=20,
        )
    )
    def test_everything_read_as_json_is_counted(self, value: object) -> None:
        """Names and punctuation too: a schema of short names is mostly punctuation."""
        tool = {"name": "t", "input_schema": {"properties": value}}
        plain = measure_request("anthropic", "messages", request()).text_bytes
        shape = measure_request("anthropic", "messages", request(tools=[tool]))
        compact = json.dumps([tool], ensure_ascii=False, separators=(",", ":"))
        assert shape.text_bytes == plain + len(compact.encode())

    @pytest.mark.parametrize(
        ("api", "params"),
        [
            ("chat.completions", {"messages": [], "response_format": {"a_long_name": 1}}),
            ("chat.completions", {"messages": [], "functions": [{"a_long_name": 1}]}),
            ("responses", {"input": [], "text": {"a_long_name": 1}}),
            ("responses", {"input": [{"output": {"a_long_name": 1}}]}),
        ],
    )
    def test_names_in_schemas_and_results_are_counted(
        self, api: str, params: dict[str, Any]
    ) -> None:
        assert measure_request("openai", api, {"model": "m", **params}).text_bytes >= 17

    def test_what_cannot_be_measured_is_reported_not_counted_as_nothing(self) -> None:
        for place in ({"tools": [object()]}, {"messages": [{"content": object()}]}):
            shape = measure_request("anthropic", "messages", request(**place))
            assert Feature.OPAQUE_INPUT in shape.unsupported

    @pytest.mark.parametrize("kind", ["web_search_2027", "something_new"])
    def test_an_unknown_kind_of_tool_is_not_taken_for_free(self, kind: str) -> None:
        params = {"model": "m", "input": "hi", "tools": [{"type": kind}]}
        shape = measure_request("openai", "responses", params)
        assert shape.unsupported == (Feature.SERVER_TOOLS,)

    def test_a_request_that_contains_itself_is_refused(self) -> None:
        loop: dict[str, Any] = {}
        loop["self"] = loop
        with pytest.raises(RequestShapeError, match="too deep"):
            measure_request("anthropic", "messages", request(tools=[loop]))

    def test_cache_control_enables_cache_write_dimensions(self) -> None:
        plain = measure_request("anthropic", "messages", request())
        cached = measure_request(
            "anthropic",
            "messages",
            request(
                system=[
                    {
                        "type": "text",
                        "text": "s",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ]
            ),
        )
        assert "input.cache_write.text" not in plain.input_dimensions
        assert {"input.cache_write_5m.text", "input.cache_write_1h.text"} <= set(
            cached.input_dimensions
        )

    def test_openai_auto_tier_considers_every_project_tier(self) -> None:
        shape = measure_request("openai", "chat.completions", {"model": "m", "messages": []})
        assert shape.requested == frozenset()
        options, gaps = BUILTIN_ATTRIBUTES.outcome_options("openai", "gpt-5", shape.requested)
        assert gaps == ()
        assert {dict(a)["service_tier"] for a in options} == {
            "default",
            "flex",
            "priority",
            "scale",
        }

    def test_requested_attributes_are_read_not_interpreted(self) -> None:
        shape = measure_request(
            "anthropic",
            "messages",
            request(service_tier="standard_only", speed="fast", inference_geo="us"),
        )
        assert dict(shape.requested) == {
            "service_tier": "standard_only",
            "speed": "fast",
            "inference_geo": "us",
        }
        with pytest.raises(RequestShapeError):
            measure_request("anthropic", "messages", request(service_tier=3))

    def test_embedding_token_arrays_are_counted_exactly(self) -> None:
        shape = measure_request("openai", "embeddings", {"model": "m", "input": [[1, 2, 3], "ab"]})
        assert (shape.token_ids, shape.text_bytes) == (3, 2)

    def test_gemini_thinking_budget_zero_disables_reasoning(self) -> None:
        shape = measure_request(
            "google",
            "generate_content",
            {"model": "m", "contents": [], "config": {"thinking_config": {"thinking_budget": 0}}},
        )
        assert shape.reasoning_disabled
        assert "output.reasoning" not in shape.output_dimensions


@pytest.mark.invariant("B2")
class TestStrictEnforcement:
    def test_verified_evidence_yields_a_verified_quote(self) -> None:
        quote = quote_bound(
            request(),
            provider="anthropic",
            api="messages",
            stack=priced_stack(),
            profiles=VERIFIED_PROFILES,
            at=AT,
            strict=True,
        )
        assert quote.quality is BoundQuality.VERIFIED
        assert quote.reasons == ()
        assert quote.hold.nanos >= quote.exact.value

    @pytest.mark.parametrize(
        ("params", "reason"),
        [
            (request(max_tokens=None), "no output-token cap"),
            (
                request(tools=[{"type": "web_search_20250305", "name": "w"}]),
                "tools run by the provider",
            ),
            (request(model="unknown-model"), "model cannot be priced"),
        ],
    )
    def test_strict_rejects_unbounded_requests(self, params: dict[str, Any], reason: str) -> None:
        with pytest.raises(UnboundedRequestError) as raised:
            quote_bound(
                params,
                provider="anthropic",
                api="messages",
                stack=priced_stack(),
                profiles=VERIFIED_PROFILES,
                at=AT,
                strict=True,
            )
        assert any(reason in r for r in raised.value.reasons)

    def test_strict_rejection_performs_no_io(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Admission decisions are pure computation: no network, files or subprocesses.
        stack = priced_stack()

        def forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("I/O attempted during a bound quote")

        monkeypatch.setattr(socket.socket, "connect", forbidden)
        monkeypatch.setattr(socket, "create_connection", forbidden)
        monkeypatch.setattr(builtins, "open", forbidden)
        monkeypatch.setattr(subprocess, "Popen", forbidden)
        for params in (request(max_tokens=None), request(model="unknown-model"), request()):
            with pytest.raises(UnboundedRequestError):
                quote_bound(
                    params,
                    provider="anthropic",
                    api="messages",
                    stack=stack,
                    profiles=builtin_profiles(),
                    at=AT,
                    strict=True,
                )

    def test_strict_rejects_provisional_and_expired_profiles(self) -> None:
        with pytest.raises(UnboundedRequestError, match="provisional"):
            quote_bound(
                request(),
                provider="anthropic",
                api="messages",
                stack=priced_stack(),
                profiles=builtin_profiles(),
                at=AT,
                strict=True,
            )
        with pytest.raises(UnboundedRequestError, match="expired"):
            quote_bound(
                request(),
                provider="anthropic",
                api="messages",
                stack=priced_stack(),
                profiles=VERIFIED_PROFILES,
                at=AT + timedelta(days=31),
                strict=True,
            )

    def test_strict_rejects_upstream_unverified_prices(self) -> None:
        unverified = CatalogStack(priced_stack().builtin)
        with pytest.raises(UnboundedRequestError, match="not provider-verified"):
            quote_bound(
                request(),
                provider="anthropic",
                api="messages",
                stack=unverified,
                profiles=VERIFIED_PROFILES,
                at=AT,
                strict=True,
            )

    def test_request_is_never_modified(self) -> None:
        params = request(
            max_tokens=None,
            system=[{"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}],
        )
        snapshot = copy.deepcopy(params)
        quote_bound(
            params,
            provider="anthropic",
            api="messages",
            stack=priced_stack(),
            profiles=VERIFIED_PROFILES,
            at=AT,
            strict=False,
        )
        assert params == snapshot

    def test_non_strict_quotes_are_labelled(self) -> None:
        quote = quote_bound(
            request(max_tokens=None),
            provider="anthropic",
            api="messages",
            stack=priced_stack(),
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert quote.quality is BoundQuality.PROVISIONAL
        assert quote.output_tokens_bound == 200_000  # context window, stated as a reason
        assert any("context window" in r for r in quote.reasons)
        partial = quote_bound(
            request(tools=[{"type": "web_search_20250305", "name": "w"}]),
            provider="anthropic",
            api="messages",
            stack=priced_stack(),
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert partial.quality is BoundQuality.PARTIAL


def envelope_for(measurement: RequestMeasurement, stack: CatalogStack, **options: Any) -> Any:
    return compile_envelope(
        measurement, stack=stack, profiles=VERIFIED_PROFILES, **{"at": AT, **options}
    )


def measured(**changes: Any) -> RequestMeasurement:
    return replace(measure_request("anthropic", "messages", request()), **changes)


class TestCostEnvelope:
    @given(
        size=st.integers(0, 10**9),
        cap=st.none() | st.integers(0, 10**9),
        choices=st.integers(1, 8),
        cache_writes=st.sampled_from([(), ("5m",), ("5m", "1h")]),
        tiers=st.booleans(),
        cheap_tier=st.booleans(),
    )
    def test_the_bound_is_the_cost_of_a_possible_execution(
        self,
        size: int,
        cap: int | None,
        choices: int,
        cache_writes: tuple[str, ...],
        tiers: bool,
        cheap_tier: bool,
    ) -> None:
        """Not only an upper bound: some execution inside the assumptions costs exactly this, so
        bounding with an envelope reserves nothing that the prices do not require."""
        stack = priced_stack(tiers=tiers, cheap_tier=cheap_tier)
        measurement = measured(
            text_bytes=size, output_cap=cap, choices=choices, cache_writes=cache_writes
        )
        bound = bound_measurement(envelope_for(measurement, stack), measurement)
        layers = [json.loads(dumps_catalog(c)) for c in stack.layers]
        options, _ = stack.attributes.outcome_options("anthropic", "m1", frozenset())
        costs = [
            oracle.price(
                layers,
                provider="anthropic",
                model="m1",
                at=AT,
                attributes=dict(attributes),
                quantities={d_in: count, d_out: bound.output_tokens},
                neutral=lambda key, value, _dimension: (key, value) in _NEUTRAL_OUTCOMES,
            ).total
            for attributes in options
            for count in {bound.input_tokens, min(bound.input_tokens, 200_000)}
            for d_in in measurement.input_dimensions
            for d_out in measurement.output_dimensions
        ]
        assert bound.exact.value == max(Fraction(n, d) for n, d in costs)
        assert bound.hold_nano == math.ceil(bound.exact.value)
        assert bound.output_tokens == (200_000 if cap is None else cap) * choices

    def test_numbers_worked_out_by_hand(self) -> None:
        """5 text bytes and 1 message: 5 + 16 + 8 = 29 input tokens, at most 1,000 out.
        Priority costs twice the standard price: 29 x 6 + 1000 x 30 micro-USD."""
        measurement = measured(text_bytes=5, messages=1, tools=0, output_cap=1_000)
        bound = bound_measurement(envelope_for(measurement, priced_stack()), measurement)
        assert (bound.input_tokens, bound.hold_nano) == (29, 30_174_000)
        assert "service_tier=priority" in bound.label

    @pytest.mark.parametrize("basis", [("output.",), ("input.", "output."), ("input.text",)])
    def test_a_tier_that_input_size_does_not_decide_is_never_assumed_cheap(
        self, basis: tuple[str, ...]
    ) -> None:
        """The price can double at 1,000 tokens of something the request does not reveal."""
        models = [ModelEntry(provider="anthropic", model="m1", context_window=200_000)]
        rules = [
            rule(
                f"tiered-{dimension}{when.get('service_tier', '')}",
                dimension,
                "1",
                provider="anthropic",
                model="m1",
                when=when,
                tiers=[(1_000, "2")],
                tier_basis=basis,
            )
            for dimension in DIMS
            for when in ({}, {"service_tier": "priority"})
        ]
        measurement = measured(text_bytes=76, messages=1, output_cap=5_000)
        stack = CatalogStack(catalog(rules, models=models))
        bound = bound_measurement(envelope_for(measurement, stack), measurement)
        assert bound.hold_nano == (100 + 5_000) * 2_000

    def test_the_wire_form_is_lossless_and_identified_by_its_content(self) -> None:
        envelope = envelope_for(measured(cache_writes=("5m",)), priced_stack(tiers=True))
        data = json.loads(json.dumps(envelope.to_json_dict()))
        assert CostEnvelope.from_json_dict(data) == envelope
        data["segments"][0]["rates"][0]["input"] -= 1
        with pytest.raises(ValueError, match="does not match its id"):
            CostEnvelope.from_json_dict(data)
        with pytest.raises(ValueError, match="version"):
            CostEnvelope.from_json_dict({**envelope.to_json_dict(), "v": 2})

    def test_it_covers_every_size_of_one_class_only(self) -> None:
        measurement = measured()
        envelope = envelope_for(measurement, priced_stack())
        assert envelope.covers(replace(measurement, text_bytes=10**6, output_cap=None), AT)
        other = replace(measurement, requested=frozenset({("service_tier", "standard_only")}))
        assert not envelope.covers(other, AT)
        with pytest.raises(ValueError, match="another class"):
            bound_measurement(envelope, other)

    def test_it_ends_when_a_price_or_a_verification_changes(self) -> None:
        expiry = AT + timedelta(days=30)
        envelope = envelope_for(measured(), priced_stack())
        assert envelope.quality is BoundQuality.VERIFIED
        assert envelope.valid_until == expiry
        assert not envelope.covers(measured(), expiry)
        assert envelope_for(measured(), priced_stack(), at=expiry).quality is (
            BoundQuality.PROVISIONAL
        )
        change = AT + timedelta(days=1)
        models = [ModelEntry(provider="anthropic", model="m1", context_window=200_000)]
        rules = [
            rule(
                f"{dimension}-{start:%d}{when.get('service_tier', '')}",
                dimension,
                price,
                provider="anthropic",
                model="m1",
                when=when,
                start=start,
                end=end,
            )
            for dimension in DIMS
            for when in ({}, {"service_tier": "priority"})
            for start, end, price in ((T0, change, "1"), (change, None, "9"))
        ]
        stack = CatalogStack(catalog(rules, models=models))
        before, after = (envelope_for(measured(), stack, at=t) for t in (AT, change))
        assert (before.valid_from, before.valid_until) == (T0, change)
        assert after.valid_from == change
        assert (
            bound_measurement(after, measured()).hold_nano
            == 9 * bound_measurement(before, measured()).hold_nano
        )


class TestMeasurementContract:
    def test_the_wire_form_is_lossless(self) -> None:
        measurement = measured(cache_writes=("1h", "5m"), unsupported=(Feature.SERVER_TOOLS,))
        data = json.loads(json.dumps(measurement.to_json_dict()))
        names = {"provider": "anthropic", "api": "messages", "model": "m1"}
        assert RequestMeasurement.from_json_dict(data, **names) == measurement

    def test_it_contains_no_part_of_the_request(self) -> None:
        secret = "SECRET-CONTENT"
        content = [{"type": "text", "text": secret, "cache_control": {"type": "ephemeral"}}]
        for provider, api, params in (
            (
                "anthropic",
                "messages",
                request(
                    system=content,
                    messages=[{"role": "user", "content": content}],
                    tools=[{"name": secret, "input_schema": {secret: secret}}],
                    metadata={"user_id": secret},
                ),
            ),
            (
                "openai",
                "responses",
                {"model": "m", "input": secret, "instructions": secret, "user": secret},
            ),
            ("google", "generate_content", {"model": "m", "contents": [{"parts": [secret]}]}),
        ):
            measurement = measure_request(provider, api, params)
            assert measurement.text_bytes >= len(secret)
            assert secret not in json.dumps(measurement.to_json_dict())

    @pytest.mark.parametrize(
        "change",
        [
            {"v": 2},
            {"prompt": "SECRET"},
            {"requested": {"service_tier": "SECRET with spaces"}},
            {"requested": {"user": "SECRET"}},
            {"unsupported": ["SECRET"]},
            {"cache_writes": ["SECRET"]},
            {"text_bytes": -1},
            {"text_bytes": "SECRET"},
            {"messages": True},
            {"output_cap": 1.5},
            {"choices": 0},
        ],
    )
    def test_anything_else_is_refused_without_repeating_it(self, change: dict[str, Any]) -> None:
        with pytest.raises(MeasurementError) as raised:
            RequestMeasurement.from_json_dict(
                {**measured().to_json_dict(), **change},
                provider="anthropic",
                api="messages",
                model="m1",
            )
        assert "SECRET" not in str(raised.value)

    @pytest.mark.parametrize("field", sorted(measured().to_json_dict()))
    def test_a_missing_field_is_never_a_zero(self, field: str) -> None:
        data = measured().to_json_dict()
        del data[field]
        with pytest.raises(MeasurementError):
            RequestMeasurement.from_json_dict(
                data, provider="anthropic", api="messages", model="m1"
            )


_NEUTRAL_OUTCOMES = {
    ("service_tier", "standard"),
    ("speed", "standard"),
    ("inference_geo", "global"),
}


@pytest.mark.invariant("B1")
class TestBoundDominance:
    @given(
        text=st.text(min_size=1, max_size=200),
        repeat=st.integers(1, 4_000),
        messages=st.integers(1, 5),
        cap=st.integers(1, 300_000),
        cached=st.booleans(),
        tiers=st.booleans(),
        cheap_tier=st.booleans(),
        tier_option=st.sampled_from(["auto", "standard_only"]),
        split=st.lists(st.integers(0, 10**6), min_size=8, max_size=8),
        chosen_option=st.integers(0, 7),
        data=st.data(),
    )
    def test_actual_cost_never_exceeds_verified_bound(
        self,
        text: str,
        repeat: int,
        messages: int,
        cap: int,
        cached: bool,
        tiers: bool,
        cheap_tier: bool,
        tier_option: str,
        split: list[int],
        chosen_option: int,
        data: st.DataObject,
    ) -> None:
        stack = priced_stack(tiers=tiers, cheap_tier=cheap_tier)
        text = text * repeat  # spans the 200k-token tier threshold
        system = [
            {
                "type": "text",
                "text": text,
                **({"cache_control": {"type": "ephemeral", "ttl": "1h"}} if cached else {}),
            }
        ]
        params = request(
            max_tokens=cap,
            system=system,
            service_tier=tier_option,
            messages=[{"role": "user", "content": text}] * messages,
        )
        quote = quote_bound(
            params,
            provider="anthropic",
            api="messages",
            stack=stack,
            profiles=VERIFIED_PROFILES,
            at=AT,
            strict=True,
        )
        shape = measure_request("anthropic", "messages", params)

        # Provider behaviour inside the profile assumptions: any allocation of at most the
        # input bound across the request's possible input dimensions, output within the cap.
        input_dims = shape.input_dimensions
        weights = split[: len(input_dims)]
        total_weight = sum(weights) or 1
        bound = quote.input_tokens_bound
        # Any count up to the bound, with tier boundaries sampled explicitly (cliff pricing is
        # not monotone when a tier is cheaper than the base price).
        actual_input = data.draw(
            st.sampled_from(sorted({bound, min(bound, 200_000), min(bound, 200_001)}))
            | st.integers(0, bound)
        )
        quantities = {
            d: actual_input * w // total_weight for d, w in zip(input_dims, weights, strict=True)
        }
        reasoning = cap * split[-2] // 10**6
        quantities["output.reasoning"] = reasoning
        quantities["output.text"] = cap - reasoning
        options, gaps = stack.attributes.outcome_options("anthropic", "m1", shape.requested)
        assert gaps == ()
        attributes = dict(options[chosen_option % len(options)])

        layers = [json.loads(dumps_catalog(c)) for c in stack.layers]
        actual = oracle.price(
            layers,
            provider="anthropic",
            model="m1",
            at=AT,
            attributes=attributes,
            quantities=quantities,
            neutral=lambda key, value, _dimension: (key, value) in _NEUTRAL_OUTCOMES,
        )
        assert actual.outcome == "ok"
        numerator, denominator = actual.total
        assert Fraction(numerator, denominator) <= quote.exact.value <= quote.hold.nanos


class TestBuiltinCatalogQuotes:
    @pytest.mark.parametrize(
        ("provider", "api", "params"),
        [
            (
                "openai",
                "chat.completions",
                {
                    "model": "gpt-4o",
                    "max_completion_tokens": 256,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            ),
            (
                "anthropic",
                "messages",
                {
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 256,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            ),
            (
                "google",
                "generate_content",
                {
                    "model": "gemini-2.5-flash",
                    "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                    "config": {"max_output_tokens": 256, "thinking_config": {"thinking_budget": 0}},
                },
            ),
        ],
    )
    def test_real_catalog_supports_provisional_quotes_but_not_strict(
        self, provider: str, api: str, params: dict[str, Any]
    ) -> None:
        stack = CatalogStack(builtin_catalog())
        quote = quote_bound(
            params,
            provider=provider,
            api=api,
            stack=stack,
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert quote.quality in {BoundQuality.PROVISIONAL, BoundQuality.PARTIAL}
        assert quote.hold.nanos > 0
        with pytest.raises(UnboundedRequestError):
            quote_bound(
                params,
                provider=provider,
                api=api,
                stack=stack,
                profiles=builtin_profiles(),
                at=AT,
                strict=True,
            )
