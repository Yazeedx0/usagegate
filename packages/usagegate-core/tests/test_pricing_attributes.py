import copy
import json
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from catalog_fixtures import catalog, multiplier, rule

from usagegate_core.bounds import (
    BoundQuality,
    UnboundedRequestError,
    builtin_profiles,
    quote_bound,
)
from usagegate_core.pricing import (
    BillableUsage,
    CatalogStack,
    MissingPriceError,
    ModelEntry,
    PricedCharge,
    PricingContext,
    builtin_catalog,
)
from usagegate_core.pricing.attributes import (
    BUILTIN_ATTRIBUTES,
    AttributeRegistry,
    AttributeSemantics,
    AttributeValueRule,
    ExecutionOutcomes,
    UnresolvedReason,
)
from usagegate_core.providers import adapter_for, normalize
from usagegate_core.usage import InconsistentUsageError, UsageRecord

# Regression suite for the M2 review finding "silent pricing fallback": an attribute value that
# changes the price must never be priced with the unconditioned (standard) rule unless the owning
# catalog layer prices it explicitly or the provider documents it as price-neutral.


AT = datetime(2026, 12, 20, 12, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures" / "providers"
STACK = CatalogStack(builtin_catalog())


def payload(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text())["payload"]
    return copy.deepcopy(data)


def billable(record: UsageRecord, *, drop: tuple[str, ...] = ()) -> BillableUsage:
    return BillableUsage(tuple((d, q) for d, q in record.billable().quantities if d not in drop))


def price(
    record: UsageRecord, model: str, requested: dict[str, str] | None = None, **kw: Any
) -> PricedCharge:
    context = PricingContext.of(
        record.provider, model, AT, dict(record.attributes), requested or {}
    )
    return STACK.price(billable(record, **kw), context)


def refusal(record: UsageRecord, model: str, **kw: Any) -> MissingPriceError:
    with pytest.raises(MissingPriceError) as raised:
        price(record, model, **kw)
    return raised.value


def reasons(error: MissingPriceError) -> set[tuple[UnresolvedReason, tuple[str, str] | None]]:
    return {(u.reason, u.attribute) for u in error.unresolved}


@pytest.mark.invariant("U4")
class TestRegistry:
    def test_absent_entries_are_unknown_never_neutral(self) -> None:
        assert (
            BUILTIN_ATTRIBUTES.semantics(
                "openai", "gpt-5", ("service_tier", "mystery"), "input.text"
            )
            is AttributeSemantics.UNKNOWN
        )
        assert (
            BUILTIN_ATTRIBUTES.semantics("acme", "m", ("anything", "x"), "input.text")
            is AttributeSemantics.UNKNOWN
        )

    def test_model_and_dimension_scopes(self) -> None:
        geo = ("inference_geo", "us")
        registry = BUILTIN_ATTRIBUTES
        assert registry.semantics("anthropic", "claude-opus-4-6", geo, "input.cache_read.text") is (
            AttributeSemantics.PRICED
        )
        # Server-tool fees under "us" are undocumented.
        assert registry.semantics("anthropic", "claude-opus-4-6", geo, "tool.web_search.calls") is (
            AttributeSemantics.UNKNOWN
        )
        # Older models reject "us"; it has no semantics there.
        assert registry.semantics("anthropic", "claude-3-haiku", geo, "input.text") is (
            AttributeSemantics.UNKNOWN
        )

    def test_outcomes_are_model_scoped(self) -> None:
        outcomes = BUILTIN_ATTRIBUTES.possible_outcomes
        assert outcomes("anthropic", "claude-opus-4-6", "inference_geo", None) == ("global", "us")
        assert outcomes("anthropic", "claude-sonnet-4-5", "inference_geo", None) == ("global",)
        assert outcomes("openai", "text-embedding-3-small", "service_tier", None) == ("default",)
        assert outcomes("openai", "gpt-5", "service_tier", "nonsense") is None

    def test_duplicate_entries_are_rejected(self) -> None:
        entry = AttributeValueRule(
            provider="p", key="k", value="v", semantics=AttributeSemantics.PRICED, evidence="e"
        )
        with pytest.raises(ValueError, match="duplicate"):
            AttributeRegistry(values=(entry, entry))
        with pytest.raises(ValueError, match="unique"):
            AttributeRegistry(
                outcomes=(
                    ExecutionOutcomes(
                        provider="p", key="k", requested=None, outcomes=("a", "a"), evidence="e"
                    ),
                )
            )


@pytest.mark.invariant("U4")
class TestOpenAI:
    @staticmethod
    def chat(model: str, tier: str | None) -> UsageRecord:
        body = payload("openai_chat.json")
        body["model"] = model
        if tier is None:
            body.pop("service_tier", None)
        else:
            body["service_tier"] = tier
        return normalize(adapter_for("openai", "chat.completions").respond(body))

    def test_priority_on_a_model_without_priority_prices_is_refused(self) -> None:
        error = refusal(self.chat("chatgpt-4o-latest", "priority"), "chatgpt-4o-latest")
        assert reasons(error) == {
            (UnresolvedReason.UNPRICED_ATTRIBUTE, ("service_tier", "priority"))
        }

    def test_priority_is_priced_by_the_explicit_priority_rule(self) -> None:
        charge = price(self.chat("gpt-5", "priority"), "gpt-5")
        assert {line.rule_id.split(":")[4] for line in charge.lines} == {"service_tier.priority"}
        standard = price(self.chat("gpt-5", "default"), "gpt-5")
        assert charge.exact_total.value > standard.exact_total.value

    def test_scale_tier_is_unsupported(self) -> None:
        error = refusal(self.chat("gpt-5", "scale"), "gpt-5")
        assert {r for r, _ in reasons(error)} == {UnresolvedReason.UNSUPPORTED_ATTRIBUTE}

    def test_executed_tier_wins_over_the_requested_tier(self) -> None:
        downgraded = price(self.chat("gpt-5", "default"), "gpt-5", {"service_tier": "priority"})
        assert dict(downgraded.billing_attributes) == {"service_tier": "default"}
        assert all(line.rule_id.split(":")[4] == "std" for line in downgraded.lines)

    def test_unreported_tier_is_resolved_only_when_the_request_determines_it(self) -> None:
        record = self.chat("gpt-5", None)
        error = refusal(record, "gpt-5", requested={"service_tier": "priority"})
        assert {r for r, _ in reasons(error)} == {UnresolvedReason.UNKNOWN_EXECUTION}
        assert set(error.dimensions) == {d for d, q in billable(record).quantities if q}
        refusal(record, "gpt-5")  # "auto" by default: any project tier
        explicit = price(record, "gpt-5", {"service_tier": "default"})
        assert dict(explicit.billing_attributes) == {"service_tier": "default"}

    def test_combined_variants_use_the_explicit_union_rule(self) -> None:
        context = PricingContext.of(
            "openai", "gpt-5", AT, {"service_tier": "priority", "processing": "batch"}
        )
        charge = STACK.price(BillableUsage.of({"input.text": 1_000_000}), context)
        (line,) = charge.lines
        assert line.rule_id.split(":")[4] == "processing.batch+service_tier.priority"


@pytest.mark.invariant("U4")
class TestAnthropic:
    @staticmethod
    def message(model: str, **usage: str) -> UsageRecord:
        body = payload("anthropic_message.json")
        body["model"] = model
        body["usage"].update(usage)
        return normalize(adapter_for("anthropic", "messages").respond(body))

    DROP = ("tool.web_fetch.calls",)  # no upstream price (refused separately, as NO_RULE)

    def test_standard_requests_are_priced(self) -> None:
        record = self.message("claude-sonnet-4-5")
        assert dict(record.attributes) == {"service_tier": "standard"}
        assert price(record, "claude-sonnet-4-5", drop=self.DROP).exact_total.value > 0

    def test_priority_tier_has_no_builtin_price(self) -> None:
        error = refusal(
            self.message("claude-sonnet-4-5", service_tier="priority"),
            "claude-sonnet-4-5",
            drop=self.DROP,
        )
        assert {r for r, _ in reasons(error)} == {UnresolvedReason.UNPRICED_ATTRIBUTE}

    def test_us_inference_geo_is_refused_until_priced(self) -> None:
        record = self.message("claude-opus-4-6", inference_geo="us")
        error = refusal(record, "claude-opus-4-6", drop=self.DROP)
        by_dimension = {u.dimension: u.reason for u in error.unresolved}
        assert by_dimension["input.text"] is UnresolvedReason.UNPRICED_ATTRIBUTE
        assert by_dimension["tool.web_search.calls"] is UnresolvedReason.UNKNOWN_ATTRIBUTE

    def test_global_inference_geo_is_neutral(self) -> None:
        record = self.message("claude-opus-4-6", inference_geo="global")
        assert price(record, "claude-opus-4-6", drop=self.DROP).exact_total.value > 0

    def test_unreported_geo_on_a_geo_capable_model_is_unknown(self) -> None:
        # The workspace default may be "us" (1.1x): without evidence the charge is unresolved.
        error = refusal(self.message("claude-opus-4-6"), "claude-opus-4-6", drop=self.DROP)
        assert {r for r, _ in reasons(error)} == {UnresolvedReason.UNKNOWN_EXECUTION}
        explicit = price(
            self.message("claude-opus-4-6"),
            "claude-opus-4-6",
            {"inference_geo": "global"},
            drop=self.DROP,
        )
        assert ("inference_geo", "global") in explicit.billing_attributes

    def test_batch_and_fast_use_their_variant_rules(self) -> None:
        batch = price(
            self.message("claude-opus-4-8", service_tier="batch", inference_geo="global"),
            "claude-opus-4-8",
            drop=(*self.DROP, "tool.web_search.calls"),
        )
        assert any("processing.batch" in line.rule_id for line in batch.lines)
        fast = price(
            self.message("claude-opus-4-8", speed="fast", inference_geo="global"),
            "claude-opus-4-8",
            drop=(*self.DROP, "tool.web_search.calls"),
        )
        assert any("speed.fast" in line.rule_id for line in fast.lines)

    def test_organization_multiplier_prices_us_geo_on_token_dimensions(self) -> None:
        org = catalog(
            [],
            [
                multiplier(
                    "us-geo",
                    "data-residency",
                    "1.1",
                    provider="anthropic",
                    model="claude-opus-4-6",
                    when={"inference_geo": "us"},
                    applies_to=("input.", "output."),
                    organization=True,
                )
            ],
            models=[ModelEntry(provider="anthropic", model="claude-opus-4-6")],
            organization="acme",
        )
        stack = CatalogStack(builtin_catalog(), org)
        record = self.message("claude-opus-4-6", inference_geo="us")
        usage = billable(record, drop=(*self.DROP, "tool.web_search.calls"))
        context = PricingContext.of("anthropic", "claude-opus-4-6", AT, dict(record.attributes))
        charged = stack.price(usage, context)
        assert {line.factor for line in charged.lines} == {Fraction(11, 10)}
        # Server-tool fees under "us" stay refused: the multiplier does not cover them.
        with pytest.raises(MissingPriceError):
            stack.price(billable(record, drop=self.DROP), context)


@pytest.mark.invariant("U4")
class TestGemini:
    @staticmethod
    def generate(model: str, **usage: str) -> UsageRecord:
        body = payload("gemini_generate.json")
        body["modelVersion"] = model
        body["usageMetadata"].pop("trafficType", None)
        body["usageMetadata"].update(usage)
        return normalize(adapter_for("google", "generate_content").respond(body))

    def test_priority_without_priority_prices_is_refused(self) -> None:
        # Regression: the M2 walkthrough priced this at standard rates.
        error = refusal(self.generate("gemini-2.5-pro", serviceTier="priority"), "gemini-2.5-pro")
        assert reasons(error) == {
            (UnresolvedReason.UNPRICED_ATTRIBUTE, ("service_tier", "priority"))
        }

    def test_priority_is_priced_where_modeled(self) -> None:
        record = self.generate("gemini-4-argon", trafficType="ON_DEMAND_PRIORITY")
        charge = price(record, "gemini-4-argon", drop=("input.image",))
        assert any("service_tier.priority" in line.rule_id for line in charge.lines)

    @pytest.mark.parametrize(
        ("traffic", "reason"),
        [
            ("ON_DEMAND_OFFPEAK", UnresolvedReason.UNKNOWN_ATTRIBUTE),
            ("PROVISIONED_THROUGHPUT", UnresolvedReason.UNSUPPORTED_ATTRIBUTE),
            ("SOMETHING_NEW", UnresolvedReason.UNKNOWN_ATTRIBUTE),
        ],
    )
    def test_unpriced_traffic_types_are_never_standard(
        self, traffic: str, reason: UnresolvedReason
    ) -> None:
        error = refusal(self.generate("gemini-2.5-pro", trafficType=traffic), "gemini-2.5-pro")
        assert {r for r, _ in reasons(error)} == {reason}

    def test_standard_and_unspecified_are_neutral(self) -> None:
        for usage in ({"trafficType": "ON_DEMAND"}, {"serviceTier": "unspecified"}, {}):
            record = self.generate("gemini-2.5-pro", **usage)
            assert price(record, "gemini-2.5-pro").exact_total.value > 0

    def test_contradictory_tier_evidence_is_rejected(self) -> None:
        with pytest.raises(InconsistentUsageError):
            self.generate("gemini-2.5-pro", serviceTier="flex", trafficType="ON_DEMAND_PRIORITY")

    def test_requested_flex_without_evidence_is_unresolved(self) -> None:
        error = refusal(
            self.generate("gemini-2.5-pro"), "gemini-2.5-pro", requested={"service_tier": "flex"}
        )
        assert {r for r, _ in reasons(error)} == {UnresolvedReason.UNKNOWN_EXECUTION}


@pytest.mark.invariant("U4")
class TestTierFallback:
    """A variant rule carries its own tiers; standard long-context tiers never leak into it."""

    REGISTRY = AttributeRegistry(
        values=(
            AttributeValueRule(
                provider="acme-ai",
                key="speed",
                value="fast",
                semantics=AttributeSemantics.PRICED,
                evidence="t",
            ),
        )
    )

    def stack(self) -> CatalogStack:
        return CatalogStack(
            catalog(
                [
                    rule("std", "input.text", "3", tiers=[(200_000, "6")], tier_basis=("input.",)),
                    rule("fast", "input.text", "10", when={"speed": "fast"}),
                ]
            ),
            attributes=self.REGISTRY,
        )

    def test_variant_without_tiers_is_flat_across_the_threshold(self) -> None:
        usage = BillableUsage.of({"input.text": 300_000})
        fast = self.stack().price(usage, PricingContext.of("acme-ai", "m1", AT, {"speed": "fast"}))
        assert fast.lines[0].tier_above is None
        assert fast.exact_total.value == 300_000 * 10 * 1_000
        standard = self.stack().price(usage, PricingContext.of("acme-ai", "m1", AT))
        assert standard.lines[0].tier_above == 200_000


@pytest.mark.invariant("U4")
class TestBounds:
    def test_openai_auto_includes_unsupported_scale_and_strict_rejects(self) -> None:
        request = {
            "model": "gpt-5",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "x"}],
        }
        quote = quote_bound(
            request,
            provider="openai",
            api="chat.completions",
            stack=STACK,
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert quote.quality is BoundQuality.PARTIAL
        assert any(
            "service_tier=scale" in r and "unsupported_attribute" in r for r in quote.reasons
        )
        with pytest.raises(UnboundedRequestError):
            quote_bound(
                request,
                provider="openai",
                api="chat.completions",
                stack=STACK,
                profiles=builtin_profiles(),
                at=AT,
                strict=True,
            )

    def test_explicit_default_tier_removes_the_gap(self) -> None:
        request = {
            "model": "gpt-5",
            "max_tokens": 100,
            "service_tier": "default",
            "messages": [{"role": "user", "content": "x"}],
        }
        quote = quote_bound(
            request,
            provider="openai",
            api="chat.completions",
            stack=STACK,
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert not any("no price" in r for r in quote.reasons)

    def test_priority_outcome_raises_the_bound(self) -> None:
        def hold(tier: str) -> int:
            request = {
                "model": "gpt-5",
                "max_tokens": 100,
                "service_tier": tier,
                "messages": [{"role": "user", "content": "x"}],
            }
            return quote_bound(
                request,
                provider="openai",
                api="chat.completions",
                stack=STACK,
                profiles=builtin_profiles(),
                at=AT,
                strict=False,
            ).hold.nanos

        assert hold("priority") > hold("default")

    def test_anthropic_geo_capable_model_without_geo_is_partial(self) -> None:
        request = {
            "model": "claude-opus-4-6",
            "max_tokens": 100,
            "service_tier": "standard_only",
            "messages": [{"role": "user", "content": "x"}],
        }
        quote = quote_bound(
            request,
            provider="anthropic",
            api="messages",
            stack=STACK,
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert quote.quality is BoundQuality.PARTIAL
        assert any("inference_geo=us" in r for r in quote.reasons)
        pinned = quote_bound(
            {**request, "inference_geo": "global"},
            provider="anthropic",
            api="messages",
            stack=STACK,
            profiles=builtin_profiles(),
            at=AT,
            strict=False,
        )
        assert pinned.quality is BoundQuality.PROVISIONAL

    def test_undocumented_request_values_are_coverage_gaps(self) -> None:
        request = {
            "model": "gpt-5",
            "max_tokens": 100,
            "service_tier": "turbo",
            "messages": [{"role": "user", "content": "x"}],
        }
        with pytest.raises(UnboundedRequestError, match="undocumented execution outcomes"):
            quote_bound(
                request,
                provider="openai",
                api="chat.completions",
                stack=STACK,
                profiles=builtin_profiles(),
                at=AT,
                strict=False,
            )


@pytest.mark.invariant("U4")
def test_requested_and_billing_attributes_are_reproducible() -> None:
    record = TestOpenAI.chat("gpt-5", "default")
    charge = price(record, "gpt-5", {"service_tier": "priority"})
    stored = charge.record()
    assert stored.requested == (("service_tier", "priority"),)
    assert stored.billing_attributes == (("service_tier", "default"),)
    assert STACK.reproduce(type(stored).from_json_dict(stored.to_json_dict())).record() == stored
