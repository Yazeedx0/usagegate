import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import upstream_oracle as oracle
from catalog_fixtures import T1, T2
from catalog_fixtures import catalog as fixture_catalog
from catalog_fixtures import rule as fixture_rule
from hypothesis import event, given, settings
from hypothesis import strategies as st

from usagegate_core.money import NANOS_PER_USD
from usagegate_core.pricing import (
    BillableUsage,
    CatalogStack,
    EffectiveBasis,
    MissingPriceError,
    PricingContext,
    SourceRef,
    catalog_fingerprint,
    cross_check,
    dumps_catalog,
    loads_catalog,
)
from usagegate_core.pricing.attributes import UnresolvedReason
from usagegate_core.pricing.upstream.discrepancies import classify_discrepancies
from usagegate_core.pricing.upstream.genai_prices import PROVIDER_DIMENSIONS, import_genai_prices
from usagegate_core.pricing.upstream.litellm import import_litellm
from usagegate_core.pricing.upstream.models_dev import import_models_dev
from usagegate_core.pricing.upstream.report import ImportFormatError, IssueCode
from usagegate_core.usage import DIMENSIONS

REPO = Path(__file__).resolve().parents[3]
PINNED = REPO / "catalog" / "upstream" / "genai-prices" / "data.json"
PUBLISHED = datetime(2026, 12, 18, 0, 10, 11, tzinfo=UTC)
UNITS = {
    "input_tokens": {
        "per": 1_000_000,
        "price_key": "input_mtok",
        "dimensions": {"family": "tokens", "direction": "input"},
    },
    "output_tokens": {
        "per": 1_000_000,
        "price_key": "output_mtok",
        "dimensions": {"family": "tokens", "direction": "output"},
    },
    "cache_read_tokens": {
        "per": 1_000_000,
        "price_key": "cache_read_mtok",
        "dimensions": {"family": "tokens", "direction": "input", "token_type": "cache_read"},
    },
    "input_audio_tokens": {
        "per": 1_000_000,
        "price_key": "input_audio_mtok",
        "dimensions": {"family": "tokens", "direction": "input", "modality": "audio"},
    },
    "web_searches": {
        "per": 1_000,
        "price_key": "web_searches_kcount",
        "dimensions": {"family": "tool_calls", "tool_type": "web_search"},
    },
    "audio_seconds": {
        "per": 3_600,
        "price_key": "audio_hours",
        "dimensions": {"family": "durations", "modality": "audio"},
    },
}


UNITS_JSON = json.dumps(UNITS)


def raw_model(prices: str) -> str:
    """A hand-written v3 document (raw text keeps exact float literals and NaN as written)."""
    model = '{"id": "m1", "match": {"equals": "m1"}, "prices": ' + prices + "}"
    return (
        '{"units": '
        + UNITS_JSON
        + ', "providers": [{"id": "anthropic", "models": ['
        + model
        + "]}]}"
    )


def source(published: datetime = PUBLISHED) -> SourceRef:
    return SourceRef(
        source_id="genai-prices",
        name="genai-prices v3",
        uri="urn:test",
        revision="test",
        license="MIT",
        retrieved_at=published + timedelta(days=2),
        upstream_published_at=published,
    )


def document(*models: dict[str, Any], provider: str = "anthropic") -> str:
    return json.dumps({"units": UNITS, "providers": [{"id": provider, "models": list(models)}]})


def run(*models: dict[str, Any]) -> Any:
    return import_genai_prices(
        document(*models), source=source(), catalog_id="builtin", version="t"
    )


def price(result: Any, quantities: dict[str, int], at: datetime, **attributes: str) -> Fraction:
    # Executed evidence as the Anthropic adapter reports it (standard tier unless batch).
    executed = {"service_tier": "batch" if "processing" in attributes else "standard"}
    charge = CatalogStack(result.catalog).price(
        BillableUsage.of(quantities),
        PricingContext.of("anthropic", "m1", at, {**executed, **attributes}),
    )
    return charge.exact_total.value


AFTER = PUBLISHED + timedelta(days=1)


@pytest.mark.invariant("P2")
class TestTranslationSemantics:
    def test_tiers_apply_strictly_above_start_to_all_tokens(self) -> None:
        result = run(
            {
                "id": "m1",
                "match": {"equals": "m1"},
                "prices": {
                    "input_mtok": {"base": 3, "tiers": [{"start": 200000, "price": 6}]},
                    "output_mtok": 15,
                },
            }
        )
        assert price(result, {"input.text": 200_000}, AFTER) == 200_000 * 3 * NANOS_PER_USD / 10**6
        assert price(result, {"input.text": 200_001}, AFTER) == 200_001 * 6 * NANOS_PER_USD / 10**6

    def test_unpriced_leaf_falls_back_to_its_nearest_priced_ancestor(self) -> None:
        result = run(
            {"id": "m1", "match": {"equals": "m1"}, "prices": {"input_mtok": 2, "output_mtok": 10}}
        )
        rules = {r.dimension: r for r in result.catalog.rules}
        assert rules["input.cache_read.text"].nano_per_block == 2 * NANOS_PER_USD
        assert rules["output.reasoning"].nano_per_block == 10 * NANOS_PER_USD
        assert rules["output.reasoning"].provenance.note == "from output_mtok"

    def test_incomparable_ancestors_with_different_prices_stay_unpriced(self) -> None:
        result = run(
            {
                "id": "m1",
                "match": {"equals": "m1"},
                "prices": {
                    "input_mtok": 1,
                    "cache_read_mtok": "0.1",
                    "input_audio_mtok": 7,
                    "output_mtok": 2,
                },
            }
        )
        # A cached audio leaf would need cache_audio_read_mtok; it is not a provider leaf here,
        # so check the report path with a provider that does produce it.
        google = import_genai_prices(
            document(
                {
                    "id": "g1",
                    "match": {"equals": "g1"},
                    "prices": {
                        "input_mtok": 1,
                        "cache_read_mtok": "0.1",
                        "input_audio_mtok": 7,
                        "output_mtok": 2,
                    },
                },
                provider="google",
            ),
            source=source(),
            catalog_id="builtin",
            version="t",
        )
        assert IssueCode.AMBIGUOUS_LEAF_PRICE in {i.code for i in google.report.issues}
        assert "input.cache_read.audio" not in {r.dimension for r in google.catalog.rules}
        # Anthropic adapters never produce audio leaves, so the audio price is reported unmapped.
        assert [(i.code, i.detail) for i in result.report.issues] == [
            (IssueCode.UNSUPPORTED_PRICE_KEY, "no UsageGate dimension for input_audio_mtok")
        ]

    def test_standard_last_active_and_variant_first_active(self) -> None:
        model = {
            "id": "m1",
            "match": {"equals": "m1"},
            "prices": [
                {"prices": {"input_mtok": 3, "output_mtok": 15}},
                {
                    "constraint": {"start_date": "2027-01-01"},
                    "prices": {"input_mtok": 2, "output_mtok": 10},
                },
            ],
            "price_variants": [
                {
                    "when": {"processing": "batch"},
                    "constraint": {"start_date": "2027-02-01"},
                    "prices": {"input_mtok": "0.75"},
                },
                {
                    "when": {"processing": "batch"},
                    "constraint": {"start_date": "2026-10-14"},
                    "prices": {"input_mtok": "1.5"},
                },
            ],
        }
        result = run(model)
        per = NANOS_PER_USD
        assert price(result, {"input.text": 10**6}, AFTER) == 3 * per
        assert price(result, {"input.text": 10**6}, datetime(2027, 1, 15, tzinfo=UTC)) == 2 * per
        assert (
            price(result, {"input.text": 10**6}, AFTER, processing="batch") == Fraction(3, 2) * per
        )
        assert (
            price(
                result, {"input.text": 10**6}, datetime(2027, 3, 1, tzinfo=UTC), processing="batch"
            )
            == Fraction(3, 4) * per
        )
        # Keys a variant does not supply keep the standard price.
        assert price(result, {"output.text": 10**6}, AFTER, processing="batch") == 15 * per

    def test_overlapping_variant_families_get_union_rules(self) -> None:
        model = {
            "id": "m1",
            "match": {"equals": "m1"},
            "prices": {"input_mtok": 4, "output_mtok": 8},
            "price_variants": [
                {
                    "when": {"processing": "batch"},
                    "constraint": {"start_date": "2026-10-14"},
                    "prices": {"input_mtok": 2},
                },
                {
                    "when": {"service_tier": "flex"},
                    "constraint": {"start_date": "2026-10-14"},
                    "prices": {"input_mtok": 1, "output_mtok": 4},
                },
            ],
        }
        result = run(model)
        per = NANOS_PER_USD
        # Upstream: per key, the first matching variant in list order wins.
        assert (
            price(result, {"input.text": 10**6}, AFTER, processing="batch", service_tier="flex")
            == 2 * per
        )
        assert (
            price(result, {"output.text": 10**6}, AFTER, processing="batch", service_tier="flex")
            == 4 * per
        )

    def test_undated_prices_start_at_publication_and_unknown_history_is_omitted(self) -> None:
        model = {
            "id": "m1",
            "match": {"equals": "m1"},
            "prices": [
                {"prices": {"input_mtok": 3, "output_mtok": 15}},
                {
                    "constraint": {"start_date": "2026-11-01"},
                    "prices": {"input_mtok": 2, "output_mtok": 10},
                },
            ],
        }
        result = run(model)
        starts = {(r.effective.start, r.provenance.effective_basis) for r in result.catalog.rules}
        assert {s for s, _ in starts} == {datetime(2026, 11, 1, tzinfo=UTC)}
        assert {b for _, b in starts} == {EffectiveBasis.UPSTREAM_DECLARED}
        assert IssueCode.OMITTED_UNKNOWN_START in {i.code for i in result.report.issues}
        with pytest.raises(MissingPriceError):
            price(result, {"input.text": 1}, datetime(2026, 10, 1, tzinfo=UTC))
        undated = run({"id": "m1", "match": {"equals": "m1"}, "prices": {"input_mtok": 3}})
        rule = next(r for r in undated.catalog.rules if r.dimension == "input.text")
        assert (rule.effective.start, rule.provenance.effective_basis) == (
            PUBLISHED,
            EffectiveBasis.FIRST_OBSERVED,
        )

    def test_time_of_day_constraints_and_unknown_units_are_reported(self) -> None:
        result = run(
            {
                "id": "m1",
                "match": {"equals": "m1"},
                "prices": [
                    {"prices": {"input_mtok": 3, "audio_hours": 1}},
                    {
                        "constraint": {"start_time": "16:30", "end_time": "00:30"},
                        "prices": {"input_mtok": 1},
                    },
                ],
            }
        )
        codes = {i.code for i in result.report.issues}
        assert {IssueCode.UNSUPPORTED_CONSTRAINT, IssueCode.UNSUPPORTED_PRICE_KEY} <= codes

    def test_match_translation_and_unsafe_regex(self) -> None:
        result = run(
            {
                "id": "m1",
                "match": {
                    "or": [
                        {"equals": "m1-alias"},
                        {"starts_with": "m1-"},
                        {"contains": "mone"},
                        {"regex": "^em1[0-9]"},
                        {"regex": "(a+)+"},
                        {"and": [{"equals": "x"}]},
                    ]
                },
                "prices": {"input_mtok": 1},
            }
        )
        entry = result.catalog.models[0]
        assert entry.aliases == frozenset({"m1-alias"})
        assert entry.prefixes == ("m1-",)
        stack = CatalogStack(result.catalog)
        for name in ("m1", "m1-alias", "m1-2026", "xmonex", "em15"):
            assert stack.resolve_model("anthropic", name) == "m1"
        unsupported = [i for i in result.report.issues if i.code is IssueCode.UNSUPPORTED_MATCH]
        assert len(unsupported) == 2  # the unsafe regex and the 'and' clause


@pytest.mark.invariant("P1")
class TestExactAndDeterministicImport:
    def test_json_floats_strings_and_ints_are_exact(self) -> None:
        raw = raw_model('{"input_mtok": 0.0000375, "output_mtok": "1e-7", "cache_read_mtok": 3}')
        rules = {
            r.dimension: r.nano_per_block
            for r in import_genai_prices(
                raw, source=source(), catalog_id="b", version="t"
            ).catalog.rules
        }
        assert rules["input.text"] == Fraction("0.0000375") * NANOS_PER_USD == 37_500
        assert rules["output.text"] == Fraction(1, 10**7) * NANOS_PER_USD
        assert rules["input.cache_read.text"] == 3 * NANOS_PER_USD

    @pytest.mark.parametrize(
        "raw",
        [
            "{",
            '{"units": {}, "providers": [], "extra": 1}',
            '{"units": {}, "providers": {}}',
            '{"units": {"x": {"per": 1.5, "price_key": "k", "dimensions": {}}}, "providers": []}',
            raw_model('{"input_mtok": NaN}'),
            raw_model('{"input_mtok": {"base": 1, "tiers": [{"start": 1.5, "price": 2}]}}'),
            raw_model('{"input_mtok": "1/3"}'),
        ],
    )
    def test_malformed_files_are_rejected_entirely(self, raw: str) -> None:
        with pytest.raises(ImportFormatError):
            import_genai_prices(raw, source=source(), catalog_id="b", version="t")

    def test_pinned_import_is_deterministic(self) -> None:
        raw = PINNED.read_bytes()
        first = import_genai_prices(raw, source=source(), catalog_id="builtin", version="t")
        second = import_genai_prices(raw, source=source(), catalog_id="builtin", version="t")
        assert catalog_fingerprint(first.catalog) == catalog_fingerprint(second.catalog)
        assert first.report == second.report

    def test_pinned_import_round_trips_exactly_through_the_snapshot_format(self) -> None:
        imported = import_genai_prices(
            PINNED.read_bytes(), source=source(), catalog_id="builtin", version="t"
        ).catalog
        for compact in (False, True):
            text = dumps_catalog(imported, compact=compact)
            restored = loads_catalog(text)
            # Rule order is not semantic (the snapshot writer canonicalizes it).
            assert set(restored.rules) == set(imported.rules)
            assert set(restored.models) == set(imported.models)
            assert catalog_fingerprint(restored) == catalog_fingerprint(imported)
            assert dumps_catalog(restored, compact=compact) == text


_RAW = json.loads(PINNED.read_bytes(), parse_float=Decimal)
_RESULT = import_genai_prices(
    PINNED.read_bytes(), source=source(), catalog_id="builtin", version="t"
)
_STACK = CatalogStack(_RESULT.catalog)
_MODELS = {
    (p["id"], m["id"]): m
    for p in _RAW["providers"]
    if p["id"] in PROVIDER_DIMENSIONS
    for m in p["models"]
    if any(e.model == m["id"] and e.provider == p["id"] for e in _RESULT.catalog.models)
}


_NEUTRAL_EXECUTION: dict[str, dict[str, str]] = {
    "openai": {"service_tier": "default"},
    "anthropic": {"service_tier": "standard", "speed": "standard", "inference_geo": "global"},
    "google": {"service_tier": "standard"},
}


@pytest.mark.invariant("P2")
@settings(max_examples=300)
@given(
    key=st.sampled_from(sorted(_MODELS)),
    at=st.sampled_from(
        [PUBLISHED, PUBLISHED + timedelta(days=3), datetime(2027, 6, 1, tzinfo=UTC)]
    ),
    attributes=st.sampled_from(
        [
            {},
            {"processing": "batch"},
            {"service_tier": "flex"},
            {"service_tier": "priority"},
            {"processing": "batch", "service_tier": "flex"},
            {"speed": "fast"},
        ]
    ),
    data=st.data(),
)
def test_catalog_prices_exactly_like_upstream_algorithm(
    key: tuple[str, str], at: datetime, attributes: dict[str, str], data: st.DataObject
) -> None:
    provider, model_id = key
    dims = sorted(PROVIDER_DIMENSIONS[provider])
    quantities = data.draw(
        st.dictionaries(st.sampled_from(dims), st.integers(0, 3_000_000), min_size=1, max_size=6)
    )
    usage = BillableUsage.of(quantities)
    # Executed evidence always carries the neutral defaults a real response would report.
    executed = {**_NEUTRAL_EXECUTION[provider], **attributes}
    if provider == "anthropic" and "processing" in attributes:
        executed["service_tier"] = "batch"
    context = PricingContext.of(provider, model_id, at, executed)
    leaves = {DIMENSIONS[d].facets: q for d, q in quantities.items()}
    expected = oracle.cost_nano(_RAW["units"], _MODELS[key], at, attributes, leaves)
    try:
        actual = _STACK.price(usage, context).exact_total.value
    except MissingPriceError as error:
        # Two intentional divergences from upstream, which never refuses:
        # 1. a leaf upstream would charge at zero (no unique priced ancestor) stays unpriced;
        # 2. an attribute value upstream does not model for this model (it would silently charge
        #    the standard price) is refused unless documented as price-neutral.
        merged = oracle.merged_prices(_MODELS[key], at, attributes)
        modeled = oracle.active_variant_attributes(_MODELS[key], at)
        for unresolved in error.unresolved:
            if unresolved.reason is UnresolvedReason.NO_RULE:
                assert unresolved.dimension is not None
                facets = DIMENSIONS[unresolved.dimension].facets
                ancestors = oracle.priced_ancestors(_RAW["units"], merged, facets)
                assert len(ancestors) != 1, f"{unresolved} has a unique upstream price"
            else:
                assert unresolved.reason is not UnresolvedReason.UNKNOWN_EXECUTION
                assert unresolved.attribute not in modeled, f"{unresolved}: upstream models it"
        event(f"refused: {sorted({u.reason.value for u in error.unresolved})}")
        return
    assert actual == expected


class TestReferenceSources:
    def test_litellm_per_token_prices_scale_exactly_and_variants_partition(self) -> None:
        raw = json.dumps(
            {
                "m1": {
                    "litellm_provider": "anthropic",
                    "input_cost_per_token": "3e-06",
                    "output_cost_per_token": 1.5e-05,
                    "input_cost_per_token_batches": "1.5e-06",
                    "input_cost_per_token_flex": "1e-06",
                },
                "bedrock/m1": {"litellm_provider": "bedrock", "input_cost_per_token": 1},
                "unknown": {"litellm_provider": "anthropic", "input_cost_per_token": "1e-06"},
            }
        )
        result = import_litellm(
            raw, source=source(), resolve=lambda _provider, n: "m1" if n == "m1" else None
        )
        base = {r.dimension: r.nano_per_block for r in result.catalog.rules}
        assert base["input.text"] == 3 * NANOS_PER_USD
        assert base["output.text"] == 15 * NANOS_PER_USD
        assert [c.catalog_id for c in result.partitions] == [
            "litellm-reference:processing",
            "litellm-reference:service_tier",
        ]
        assert IssueCode.UNMAPPED_MODEL in {i.code for i in result.report.issues}

    def test_models_dev_toml_is_parsed_exactly(self) -> None:
        toml = """
[cost.text.input]
price = 2.5
cache = { read = 0.25, write = { "5m" = 3.125, "1h" = 5 } }

[[cost.text.input.overrides]]
when = { context = { gt = 200_000 } }
price = 5

[cost.text.output]
price = 10

[[cost.multipliers]]
when = { batch = { equals = true } }
factor = { text = 0.5 }

[[cost.multipliers]]
when = { region = { equals = "us" } }
factor = { text = 1.1 }
"""
        result = import_models_dev(
            {"providers/anthropic/models/m1.toml": toml},
            source=source(),
            resolve=lambda _provider, n: n,
        )
        rules = {
            (r.dimension, tuple(r.when)): r for c in result.comparison_catalogs() for r in c.rules
        }
        assert rules[("input.text", ())].nano_per_block == Fraction(5, 2) * NANOS_PER_USD
        assert rules[("input.text", ())].tiers[0].above == 200_000
        assert (
            rules[("input.text", (("processing", "batch"),))].nano_per_block
            == Fraction(5, 4) * NANOS_PER_USD
        )
        assert rules[("input.cache_write_1h.text", ())].nano_per_block == 5 * NANOS_PER_USD
        assert IssueCode.UNSUPPORTED_CONSTRAINT in {i.code for i in result.report.issues}

    def test_discrepancies_are_detected_without_changing_verification(self) -> None:
        primary = run(
            {"id": "m1", "match": {"equals": "m1"}, "prices": {"input_mtok": 3, "output_mtok": 15}}
        )
        raw = json.dumps(
            {
                "m1": {
                    "litellm_provider": "anthropic",
                    "input_cost_per_token": "3e-06",
                    "output_cost_per_token": "1.4e-05",
                }
            }
        )
        reference = import_litellm(raw, source=source(), resolve=lambda _provider, n: n)
        found = cross_check(primary.catalog, [reference.catalog], at=AFTER)
        compared = {d.dimension for d in found if d.reference is not None}
        assert compared == {"output.text", "output.reasoning"}
        assert {r.provenance.verification.value for r in primary.catalog.rules} == {
            "upstream_unverified"
        }


class TestDiscrepancyClassification:
    """Probable causes come from catalog evidence only and never alter a price (ADR-0016)."""

    @staticmethod
    def classify(primary_rules: list[Any], reference_rules: list[Any]) -> dict[str, str]:
        primary = fixture_catalog(primary_rules)
        reference = fixture_catalog(reference_rules, catalog_id="ref")
        found = cross_check(primary, [reference], at=T1)
        return {
            c.discrepancy.dimension: c.cause.value
            for c in classify_discrepancies(found, primary, at=T1)
        }

    def test_each_cause_is_recognized(self) -> None:
        primary = [
            fixture_rule("a", "input.text", "3", tiers=[(200_000, "6")], tier_basis=("input.",)),
            fixture_rule("b-old", "input.cache_read.text", "0.5", end=T1),
            fixture_rule("b", "input.cache_read.text", "0.3", start=T1, end=T2),
            fixture_rule("b-new", "input.cache_read.text", "0.2", start=T2),
            fixture_rule("c", "output.text", "10"),
            fixture_rule("d", "input.audio", "7"),
        ]
        reference = [
            fixture_rule("ra", "input.text", "3"),
            fixture_rule("rb", "input.cache_read.text", "0.2"),
            fixture_rule("rc", "output.text", "100"),
            fixture_rule("rd", "input.audio", "8"),
        ]
        assert self.classify(primary, reference) == {
            "input.text": "reference_lacks_tier",
            "input.cache_read.text": "reference_matches_scheduled_primary",
            "output.text": "power_of_ten_ratio",
            "input.audio": "unexplained",
        }
        stale = [fixture_rule("rb", "input.cache_read.text", "0.5")]
        assert self.classify(primary[1:4], stale) == {
            "input.cache_read.text": "reference_matches_superseded_primary"
        }

    def test_model_wide_ratio_needs_every_disagreement_to_agree(self) -> None:
        primary = [fixture_rule("a", "input.text", "1"), fixture_rule("b", "output.text", "4")]
        uniform = [fixture_rule("ra", "input.text", "2"), fixture_rule("rb", "output.text", "8")]
        assert set(self.classify(primary, uniform).values()) == {"model_wide_ratio"}
        mixed = [fixture_rule("ra", "input.text", "2"), fixture_rule("rb", "output.text", "12")]
        assert set(self.classify(primary, mixed).values()) == {"unexplained"}

    def test_inherited_primary_prices_are_flagged_from_provenance(self) -> None:
        result = import_genai_prices(
            raw_model('{"input_mtok": 1, "output_mtok": 2}'),
            source=source(),
            catalog_id="b",
            version="t",
        )
        notes = {r.dimension: r.provenance.note for r in result.catalog.rules}
        assert notes["input.text"] == "from input_mtok"  # text is the default modality
        assert notes["input.cache_read.text"] == (
            "from input_mtok (inherited; model lists no cache_read_mtok)"
        )
        assert notes["output.reasoning"] == "from output_mtok"  # no more specific unit defined

    def test_report_preserves_every_discrepancy_as_unresolved(self) -> None:
        report = json.loads((REPO / "catalog" / "reports" / "cross-check.json").read_text())
        for section in report["references"].values():
            assert section["unresolved"] == section["mismatches"] == len(section["details"])
            assert sum(section["by_probable_cause"].values()) == section["mismatches"]
            assert {d["status"] for d in section["details"]} == {"unresolved"}
