import json
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction

import pytest
from catalog_fixtures import T0, T1, T2, catalog, multiplier, nano, rule
from hypothesis import given
from hypothesis import strategies as st

from usagegate_core.money import INT64_MAX, MoneyOverflowError
from usagegate_core.pricing import (
    AmbiguousModelError,
    BillableUsage,
    CatalogStack,
    CatalogValidationError,
    EffectiveBasis,
    EffectivePeriod,
    InvalidCatalogEntryError,
    MissingPriceError,
    ModelEntry,
    PriceRule,
    PricingContext,
    PricingRecord,
    Provenance,
    ReproducibilityError,
    UnknownModelError,
    VerificationStatus,
)
from usagegate_core.pricing.attributes import (
    AttributeRegistry,
    AttributeSemantics,
    AttributeValueRule,
    Unresolved,
    UnresolvedReason,
)

AT = datetime(2026, 3, 1, 12, tzinfo=UTC)


FLEX = {"service_tier": "flex"}
TIERS = AttributeRegistry(
    values=(
        AttributeValueRule(
            provider="acme-ai",
            key="service_tier",
            value="standard",
            semantics=AttributeSemantics.NEUTRAL,
            evidence="test",
        ),
        *(
            AttributeValueRule(
                provider="acme-ai",
                key="service_tier",
                value=value,
                semantics=AttributeSemantics.PRICED,
                evidence="test",
            )
            for value in ("flex", "priority")
        ),
    )
)


def ctx(
    model: str = "m1",
    at: datetime = AT,
    attributes: dict[str, str] | None = None,
    **extra: str,
) -> PricingContext:
    return PricingContext.of("acme-ai", model, at, {**(attributes or {}), **extra})


def usage(**quantities: int) -> BillableUsage:
    return BillableUsage.of({k.replace("__", "."): v for k, v in quantities.items()})


BASIC = catalog(
    [
        rule("in", "input.uncached", "2.5"),
        rule("cache", "input.cache_read", "0.25"),
        rule("out", "output.text", "10"),
        rule("search", "tool.web_search.calls", "10", unit_block=1_000),
    ]
)


class TestBasicPricing:
    def test_lines_are_exact_and_total_is_their_sum(self) -> None:
        charge = CatalogStack(BASIC).price(
            usage(input__uncached=1_000, output__text=500, tool__web_search__calls=3), ctx()
        )
        amounts = {line.dimension: line.exact.value for line in charge.lines}
        assert amounts == {
            "input.uncached": Fraction(2_500_000),  # 1000 × $2.5/1M = $0.0025
            "output.text": Fraction(5_000_000),  # 500 × $10/1M
            "tool.web_search.calls": Fraction(30_000_000),  # 3 × $10/1k
        }
        assert charge.exact_total.value == Fraction(37_500_000)
        assert charge.settlement().rounded.nanos == 37_500_000

    def test_zero_quantities_cost_nothing_even_without_a_price(self) -> None:
        charge = CatalogStack(BASIC).price(usage(input__uncached=0, input__audio=0), ctx())
        assert charge.lines == ()
        assert charge.exact_total.value == 0

    def test_single_token_at_small_price_is_an_exact_tie(self) -> None:
        cheap = catalog([rule("in", "input.uncached", "0.0375")])  # $0.0375 per 1M tokens
        charge = CatalogStack(cheap).price(usage(input__uncached=1), ctx())
        assert charge.exact_total.value == Fraction(75, 2)  # 37.5 nano-USD per token
        assert charge.settlement().rounded.nanos == 38  # tie → even
        assert charge.hold().nanos == 38

    def test_sub_nano_charge_settles_to_zero_but_holds_one_nano(self) -> None:
        tiny = catalog([rule("in", "input.uncached", "0.0000375")])  # $0.0000375 per 1M tokens
        charge = CatalogStack(tiny).price(usage(input__uncached=1), ctx())
        assert charge.exact_total.value == Fraction(375, 10_000)  # 0.0375 nano-USD
        assert charge.settlement().rounded.nanos == 0
        assert charge.settlement().residue == -Fraction(375, 10_000)  # visible, not silent
        assert charge.hold().nanos == 1

    def test_extremely_large_quantities_are_exact_until_int64_rounding(self) -> None:
        stack = CatalogStack(catalog([rule("in", "input.uncached", "0.000001", unit_block=1)]))
        charge = stack.price(usage(input__uncached=INT64_MAX), ctx())  # 1e-6 USD = 1000 nano each
        assert charge.exact_total.value == Fraction(INT64_MAX) * 1_000
        with pytest.raises(MoneyOverflowError):
            charge.settlement()
        with pytest.raises(MoneyOverflowError):
            charge.hold()

    def test_quantities_must_be_known_non_negative_ints(self) -> None:
        for bad in (-1, 1.0, True, INT64_MAX + 1):
            with pytest.raises(InvalidCatalogEntryError):
                BillableUsage.of({"input.uncached": bad})  # type: ignore[dict-item]
        with pytest.raises(InvalidCatalogEntryError):
            BillableUsage.of({"Input Tokens": 1})


class TestFailureSemantics:
    def test_unknown_model(self) -> None:
        with pytest.raises(UnknownModelError):
            CatalogStack(BASIC).price(usage(input__uncached=1), ctx(model="nope"))

    def test_missing_dimensions_are_all_reported_never_zero(self) -> None:
        with pytest.raises(MissingPriceError) as raised:
            CatalogStack(BASIC).price(
                usage(input__uncached=1, input__audio=5, output__audio=7), ctx()
            )
        assert raised.value.dimensions == ("input.audio", "output.audio")

    def test_price_gap_between_periods_is_missing_not_zero(self) -> None:
        gapped = catalog(
            [
                rule("a", "input.uncached", "1", end=T1),
                rule("b", "input.uncached", "2", start=T1 + timedelta(days=1)),
            ]
        )
        with pytest.raises(MissingPriceError):
            CatalogStack(gapped).price(usage(input__uncached=1), ctx(at=T1 + timedelta(hours=1)))

    def test_aliases_resolve_and_patterns_only_when_no_exact_match(self) -> None:
        models = [
            ModelEntry(provider="acme-ai", model="m1", aliases=frozenset({"m1-latest"})),
            ModelEntry(provider="acme-ai", model="m2", patterns=(r"m\d-2026-\d{2}-\d{2}",)),
        ]
        stack = CatalogStack(
            catalog(
                [rule("a", "input.uncached", "1"), rule("b", "input.uncached", "2", model="m2")],
                models=models,
            )
        )
        assert stack.resolve_model("acme-ai", "m1-latest") == "m1"
        assert stack.resolve_model("acme-ai", "m1-2026-05-01") == "m2"
        assert stack.resolve_model("acme-ai", "m1") == "m1"

    def test_ambiguous_model_name_is_never_guessed(self) -> None:
        models = [
            ModelEntry(provider="acme-ai", model="m1", patterns=(r"m.*",)),
            ModelEntry(provider="acme-ai", model="m2", patterns=(r".*-x",)),
        ]
        stack = CatalogStack(
            catalog(
                [rule("a", "input.uncached", "1"), rule("b", "input.uncached", "2", model="m2")],
                models=models,
            )
        )
        with pytest.raises(AmbiguousModelError):
            stack.resolve_model("acme-ai", "mega-x")


class TestEffectiveDating:
    HISTORY = catalog(
        [
            rule("v1", "input.uncached", "3", start=T0, end=T1),
            rule("v2", "input.uncached", "2", start=T1),
        ]
    )

    def test_period_is_half_open(self) -> None:
        stack = CatalogStack(self.HISTORY)
        just_before = stack.price(
            usage(input__uncached=1_000_000), ctx(at=T1 - timedelta(microseconds=1))
        )
        exactly_at = stack.price(usage(input__uncached=1_000_000), ctx(at=T1))
        assert just_before.lines[0].rule_id == "v1"
        assert exactly_at.lines[0].rule_id == "v2"

    def test_offsets_are_normalized_to_utc(self) -> None:
        stack = CatalogStack(self.HISTORY)
        plus_five = timezone(timedelta(hours=5))
        local_midnight = datetime(2026, 7, 1, 4, 59, 59, tzinfo=plus_five)  # 23:59:59 UTC June 30
        assert (
            stack.price(usage(input__uncached=1), ctx(at=local_midnight)).lines[0].rule_id == "v1"
        )
        local_after = datetime(2026, 7, 1, 5, 0, 0, tzinfo=plus_five)  # 00:00 UTC July 1
        assert stack.price(usage(input__uncached=1), ctx(at=local_after)).lines[0].rule_id == "v2"

    def test_naive_datetimes_are_rejected(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            PricingContext.of("acme-ai", "m1", datetime(2026, 3, 1))  # noqa: DTZ001
        with pytest.raises(InvalidCatalogEntryError):
            EffectivePeriod(datetime(2026, 1, 1))  # noqa: DTZ001

    def test_empty_or_inverted_periods_are_rejected(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            EffectivePeriod(T1, T1)
        with pytest.raises(InvalidCatalogEntryError):
            EffectivePeriod(T1, T0)

    def test_overlapping_periods_for_the_same_price_are_rejected(self) -> None:
        with pytest.raises(CatalogValidationError, match="overlapping effective periods"):
            catalog(
                [
                    rule("a", "input.uncached", "1", start=T0, end=T2),
                    rule("b", "input.uncached", "2", start=T1),
                ]
            )

    def test_adjacent_periods_are_accepted(self) -> None:
        catalog(
            [rule("a", "input.uncached", "1", end=T1), rule("b", "input.uncached", "2", start=T1)]
        )


class TestTiers:
    TIERED = catalog(
        [
            rule(
                "in",
                "input.uncached",
                "3",
                tiers=[(200_000, "6")],
                tier_basis=("input.",),
            ),
            rule(
                "cache", "input.cache_read", "0.3", tiers=[(200_000, "0.6")], tier_basis=("input.",)
            ),
            rule("out", "output.text", "15", tiers=[(200_000, "22.5")], tier_basis=("input.",)),
        ]
    )

    @pytest.mark.parametrize(
        ("uncached", "cached", "expected_tier"),
        [(200_000, 0, None), (199_999, 1, None), (200_000, 1, 200_000), (150_000, 60_000, 200_000)],
    )
    def test_threshold_is_strictly_exceeded_by_the_whole_basis(
        self, uncached: int, cached: int, expected_tier: int | None
    ) -> None:
        charge = CatalogStack(self.TIERED).price(
            usage(input__uncached=uncached, input__cache_read=cached, output__text=10), ctx()
        )
        assert {line.tier_above for line in charge.lines} == {expected_tier}

    def test_cliff_reprices_every_unit(self) -> None:
        charge = CatalogStack(self.TIERED).price(usage(input__uncached=200_001), ctx())
        assert charge.exact_total.value == 200_001 * nano("6") / 1_000_000

    def test_multiple_tiers_select_the_highest_exceeded(self) -> None:
        stack = CatalogStack(
            catalog(
                [
                    rule(
                        "in",
                        "input.uncached",
                        "1",
                        tiers=[(10, "2"), (100, "3")],
                        tier_basis=("input.uncached",),
                    )
                ]
            )
        )
        prices = [
            stack.price(usage(input__uncached=q), ctx()).lines[0].nano_per_block
            for q in (10, 11, 100, 101)
        ]
        assert prices == [nano("1"), nano("2"), nano("2"), nano("3")]

    def test_tier_thresholds_must_increase(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            rule(
                "in", "input.uncached", "1", tiers=[(100, "2"), (100, "3")], tier_basis=("input.",)
            )
        with pytest.raises(InvalidCatalogEntryError):
            rule("in", "input.uncached", "1", tiers=[(100, "2")])


class TestVariantsAndMultipliers:
    def test_most_specific_variant_wins(self) -> None:
        stack = CatalogStack(
            catalog(
                [
                    rule("std", "input.uncached", "2"),
                    rule("flex", "input.uncached", "1", when={"service_tier": "flex"}),
                    rule(
                        "flex-eu",
                        "input.uncached",
                        "1.1",
                        when={"service_tier": "flex", "region": "eu"},
                    ),
                    rule("prio", "input.uncached", "4", when={"service_tier": "priority"}),
                ]
            )
        )
        picks = [
            stack.price(usage(input__uncached=1), ctx(attributes=attrs)).lines[0].rule_id
            for attrs in (
                {},
                {"service_tier": "flex"},
                {"service_tier": "flex", "region": "eu"},
                {"service_tier": "priority", "region": "eu"},
                {"region": "eu"},
            )
        ]
        assert picks == ["std", "flex", "flex-eu", "prio", "std"]

    def test_incomparable_compatible_variants_are_rejected(self) -> None:
        with pytest.raises(CatalogValidationError, match="incomparable"):
            catalog(
                [
                    rule("flex", "input.uncached", "1", when={"service_tier": "flex"}),
                    rule("batch", "input.uncached", "1", when={"batch": "true"}),
                ]
            )

    def test_contradictory_conditions_are_rejected(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            PriceRule(
                rule_id="x",
                provider="acme-ai",
                model="m1",
                dimension="input.uncached",
                unit_block=1,
                nano_per_block=Fraction(1),
                effective=EffectivePeriod(T0),
                provenance=rule("y", "input.uncached", "1").provenance,
                when=frozenset({("tier", "a"), ("tier", "b")}),
            )

    def test_multipliers_compose_exactly_and_commutatively(self) -> None:
        rules = [rule("in", "input.uncached", "3"), rule("out", "output.text", "7")]
        batch = multiplier("batch", "batch", "0.5", when={"batch": "true"})
        region = multiplier(
            "region", "regional", "1.1", when={"region": "us"}, applies_to=("input.",)
        )
        # region=us only affects input prices; that must be documented, not assumed.
        semantics = AttributeRegistry(
            values=(
                AttributeValueRule(
                    provider="acme-ai",
                    key="region",
                    value="us",
                    semantics=AttributeSemantics.PRICED,
                    dimensions=("input.",),
                    elsewhere=AttributeSemantics.NEUTRAL,
                    evidence="test",
                ),
            )
        )
        forward = CatalogStack(catalog(rules, [batch, region]), attributes=semantics)
        backward = CatalogStack(catalog(rules, [region, batch]), attributes=semantics)
        # Without documented semantics the output line cannot assume region=us is neutral.
        with pytest.raises(MissingPriceError) as raised:
            CatalogStack(catalog(rules, [batch, region])).price(
                usage(input__uncached=1, output__text=1),
                ctx(attributes={"batch": "true", "region": "us"}),
            )
        assert raised.value.unresolved == (
            Unresolved(
                UnresolvedReason.UNKNOWN_ATTRIBUTE, "output.text", ("region", "us"), "builtin-test"
            ),
        )
        request = usage(input__uncached=1_000_000, output__text=1_000_000)
        attrs = {"batch": "true", "region": "us"}
        charge = forward.price(request, ctx(attributes=attrs))
        assert backward.price(request, ctx(attributes=attrs)).exact_total == charge.exact_total
        factors = {line.dimension: line.factor for line in charge.lines}
        assert factors == {"input.uncached": Fraction(11, 20), "output.text": Fraction(1, 2)}
        assert charge.exact_total.value == nano("3") * Fraction(11, 20) + nano("7") / 2

    def test_multiplier_must_not_double_apply_a_variant_condition(self) -> None:
        with pytest.raises(CatalogValidationError, match="apply twice"):
            catalog(
                [
                    rule("std", "input.uncached", "2"),
                    rule("batch", "input.uncached", "1", when={"batch": "true"}),
                ],
                [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
            )

    def test_zero_or_non_decimal_factor_is_rejected(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            multiplier("z", "zero", "0")
        with pytest.raises(InvalidCatalogEntryError):
            multiplier("n", "negative", "-0.5")

    def test_same_named_multipliers_may_not_overlap(self) -> None:
        with pytest.raises(CatalogValidationError, match="share name"):
            catalog(
                [rule("in", "input.uncached", "1")],
                [multiplier("a", "discount", "0.9"), multiplier("b", "discount", "0.8", start=T1)],
            )


class TestOrganizationOverrides:
    BUILTIN = catalog(
        [
            rule("in", "input.uncached", "3"),
            rule("in-flex", "input.uncached", "1.5", when={"service_tier": "flex"}),
            rule("out", "output.text", "15"),
        ],
        [multiplier("regional", "regional", "1.1", when={"region": "us"})],
    )

    def test_override_owns_the_dimension_and_builtin_still_prices_the_rest(self) -> None:
        org = catalog(
            [
                rule("org-in", "input.uncached", "2", organization=True),
                rule("org-in-flex", "input.uncached", "1", when=FLEX, organization=True),
            ],
            organization="acme",
        )
        charge = CatalogStack(self.BUILTIN, org, TIERS).price(
            usage(input__uncached=1_000_000, output__text=1_000_000), ctx(service_tier="flex")
        )
        lines = {line.dimension: (line.catalog_id, line.rule_id) for line in charge.lines}
        assert lines == {
            "input.uncached": ("org-acme", "org-in-flex"),  # builtin flex variant NOT mixed in
            "output.text": ("builtin-test", "out"),
        }

    def test_override_without_the_requested_tier_is_refused_not_priced_at_its_base(
        self,
    ) -> None:
        # Regression (M2 review): an override that does not price flex used to apply its
        # unconditioned price to flex traffic. The builtin flex variant must not leak in either.
        org = catalog(
            [rule("org-in", "input.uncached", "2", organization=True)], organization="acme"
        )
        with pytest.raises(MissingPriceError) as raised:
            CatalogStack(self.BUILTIN, org, TIERS).price(
                usage(input__uncached=1_000_000, output__text=1_000_000), ctx(service_tier="flex")
            )
        assert raised.value.dimensions == ("input.uncached",)
        (gap,) = raised.value.unresolved
        assert gap.reason is UnresolvedReason.UNPRICED_ATTRIBUTE
        assert gap.attribute == ("service_tier", "flex")

    def test_override_only_applies_inside_its_period(self) -> None:
        org = catalog(
            [rule("org-in", "input.uncached", "2", start=T1, organization=True)],
            organization="acme",
        )
        stack = CatalogStack(self.BUILTIN, org)
        assert stack.price(usage(input__uncached=1), ctx(at=AT)).lines[0].rule_id == "in"
        assert stack.price(usage(input__uncached=1), ctx(at=T1)).lines[0].rule_id == "org-in"

    def test_override_multiplier_replaces_same_named_builtin_multiplier(self) -> None:
        org = catalog(
            [],
            [
                multiplier(
                    "org-regional", "regional", "1.05", when={"region": "us"}, organization=True
                ),
                multiplier("contract", "contract-discount", "0.8", organization=True),
            ],
            models=[ModelEntry(provider="acme-ai", model="m1")],
            organization="acme",
        )
        charge = CatalogStack(self.BUILTIN, org).price(
            usage(output__text=1_000_000), ctx(region="us")
        )
        (line,) = charge.lines
        assert line.multiplier_ids == ("contract", "org-regional")
        assert line.factor == Fraction(105, 100) * Fraction(8, 10)
        assert line.verifications == {
            VerificationStatus.UPSTREAM_UNVERIFIED,
            VerificationStatus.ORGANIZATION_OVERRIDE,
        }

    def test_layers_cannot_be_mixed_up(self) -> None:
        org = catalog(
            [rule("org-in", "input.uncached", "2", organization=True)], organization="acme"
        )
        with pytest.raises(CatalogValidationError):
            CatalogStack(org)
        with pytest.raises(CatalogValidationError):
            CatalogStack(self.BUILTIN, self.BUILTIN)

    def test_organization_catalog_only_holds_override_prices(self) -> None:
        with pytest.raises(CatalogValidationError, match="organization_override"):
            catalog([rule("x", "input.uncached", "1")], organization="acme")
        with pytest.raises(CatalogValidationError, match="builtin catalogs"):
            catalog([rule("x", "input.uncached", "1", organization=True)])


@pytest.mark.invariant("M4")
class TestExactDecimalPrices:
    def test_fractional_nano_per_block_is_allowed_and_exact(self) -> None:
        price = rule("in", "input.uncached", "0.0000000375").nano_per_block  # 37.5 nano per 1M
        assert price == Fraction(75, 2)

    @pytest.mark.parametrize("value", [Fraction(1, 3), Fraction(2, 7), Fraction(-1)])
    def test_non_terminating_or_negative_prices_are_rejected(self, value: Fraction) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            PriceRule(
                rule_id="x",
                provider="acme-ai",
                model="m1",
                dimension="input.uncached",
                unit_block=1,
                nano_per_block=value,
                effective=EffectivePeriod(T0),
                provenance=rule("y", "input.uncached", "1").provenance,
            )

    def test_prices_must_be_fractions_not_floats(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            PriceRule(
                rule_id="x",
                provider="acme-ai",
                model="m1",
                dimension="input.uncached",
                unit_block=1,
                nano_per_block=0.5,  # type: ignore[arg-type]
                effective=EffectivePeriod(T0),
                provenance=rule("y", "input.uncached", "1").provenance,
            )

    @given(st.integers(min_value=0, max_value=10**15), st.integers(min_value=0, max_value=18))
    def test_any_decimal_price_survives_unchanged(self, digits: int, places: int) -> None:
        text = f"{digits}e-{places}"
        built = rule("in", "input.uncached", text)
        assert built.nano_per_block == Fraction(digits, 10**places) * 10**9


@pytest.mark.invariant("M8")
class TestReproducibility:
    HISTORY = catalog(
        [
            rule("v1", "input.uncached", "3", end=T1),
            rule("v2", "input.uncached", "2.4", start=T1),
            rule("out", "output.text", "15"),
        ],
        [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
        version="2026.12.1",
    )

    def test_record_survives_json_and_reprices_bit_for_bit(self) -> None:
        stack = CatalogStack(self.HISTORY)
        charge = stack.price(usage(input__uncached=123_457, output__text=99_999), ctx(batch="true"))
        stored = json.loads(json.dumps(charge.record().to_json_dict()))
        record = PricingRecord.from_json_dict(stored)
        assert record == charge.record()
        replayed = stack.reproduce(record)
        assert replayed.exact_total == charge.exact_total
        assert replayed.settlement() == charge.settlement()

    def test_historical_charges_keep_their_original_price_after_a_change(self) -> None:
        stack = CatalogStack(self.HISTORY)
        before = stack.price(usage(input__uncached=1_000_000), ctx(at=AT))
        after = stack.price(usage(input__uncached=1_000_000), ctx(at=T1 + timedelta(days=1)))
        assert before.settlement().rounded.nanos == 3_000_000_000
        assert after.settlement().rounded.nanos == 2_400_000_000
        assert stack.reproduce(before.record()).lines[0].rule_id == "v1"

    def test_reproduction_requires_the_exact_historical_snapshot(self) -> None:
        charge = CatalogStack(self.HISTORY).price(usage(input__uncached=10), ctx())
        changed = catalog(
            [
                rule("v1", "input.uncached", "3.5", end=T1),
                rule("v2", "input.uncached", "2.4", start=T1),
                rule("out", "output.text", "15"),
            ],
            [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
            version="2026.12.1",
        )
        with pytest.raises(ReproducibilityError, match="exact historical snapshots"):
            CatalogStack(changed).reproduce(charge.record())

    def test_tampered_record_is_detected(self) -> None:
        stack = CatalogStack(self.HISTORY)
        record = stack.price(usage(input__uncached=10), ctx()).record()
        tampered = PricingRecord.from_json_dict({**record.to_json_dict(), "settled_nanos": 1})
        with pytest.raises(ReproducibilityError):
            stack.reproduce(tampered)

    @given(
        st.integers(min_value=0, max_value=10**12),
        st.integers(min_value=0, max_value=10**12),
        st.booleans(),
    )
    def test_pricing_is_deterministic(self, tokens_in: int, tokens_out: int, batch: bool) -> None:
        stack = CatalogStack(self.HISTORY)
        attrs = {"batch": "true"} if batch else {}
        first = stack.price(
            usage(input__uncached=tokens_in, output__text=tokens_out), ctx(attributes=attrs)
        )
        second = stack.price(
            usage(input__uncached=tokens_in, output__text=tokens_out), ctx(attributes=attrs)
        )
        assert first.record() == second.record()
        assert stack.reproduce(first.record()).record() == first.record()


class TestProvenance:
    def test_provider_verified_requires_evidence(self) -> None:
        with pytest.raises(InvalidCatalogEntryError):
            Provenance(
                source_id="synthetic",
                verification=VerificationStatus.PROVIDER_VERIFIED,
                effective_basis=EffectiveBasis.PROVIDER_ANNOUNCED,
            )

    def test_rules_must_cite_declared_sources_and_models(self) -> None:
        orphan = rule("x", "input.uncached", "1", model="ghost")
        with pytest.raises(CatalogValidationError, match="undeclared model"):
            catalog([orphan], models=[ModelEntry(provider="acme-ai", model="m1")])
