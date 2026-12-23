import json
from typing import Any

import pytest
from catalog_fixtures import T1, catalog, multiplier, rule
from hypothesis import given
from hypothesis import strategies as st

from usagegate_core.pricing import (
    FORMAT,
    PriceCatalog,
    SnapshotFormatError,
    catalog_fingerprint,
    dumps_catalog,
    encode_catalog,
    loads_catalog,
)

SAMPLE = catalog(
    [
        rule("in", "input.uncached", "0.0375", tiers=[(200_000, "0.075")], tier_basis=("input.",)),
        rule("in-flex", "input.uncached", "0.01875", when={"service_tier": "flex"}),
        rule("out", "output.text", "0.3", end=T1),
        rule("out-2", "output.text", "0.25", start=T1),
    ],
    [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
)


def raw() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(dumps_catalog(SAMPLE))
    return data


def load(data: dict[str, Any]) -> PriceCatalog:
    return loads_catalog(json.dumps(data))


class TestRoundTrip:
    def test_dump_and_load_reproduce_the_catalog_and_fingerprint(self) -> None:
        text = dumps_catalog(SAMPLE)
        loaded = loads_catalog(text)
        assert loaded == SAMPLE
        assert catalog_fingerprint(loaded) == catalog_fingerprint(SAMPLE)
        assert json.loads(text)["fingerprint"] == catalog_fingerprint(SAMPLE)
        assert json.loads(text)["format"] == FORMAT

    def test_prices_are_serialized_as_exact_decimal_strings(self) -> None:
        rules = {r["rule_id"]: r for r in raw()["rules"]}
        assert rules["in"]["usd_per_block"] == "0.0375"
        assert rules["in"]["tiers"] == [{"above": 200_000, "usd_per_block": "0.075"}]
        assert rules["in-flex"]["usd_per_block"] == "0.01875"

    def test_fingerprint_is_independent_of_array_order(self) -> None:
        data = raw()
        data["rules"].reverse()
        del data["fingerprint"]
        assert catalog_fingerprint(load(data)) == catalog_fingerprint(SAMPLE)

    @given(st.integers(min_value=1, max_value=10**15), st.integers(min_value=0, max_value=20))
    def test_any_exact_price_round_trips(self, digits: int, places: int) -> None:
        original = catalog([rule("in", "input.uncached", f"{digits}e-{places}")])
        assert loads_catalog(dumps_catalog(original)) == original

    def test_content_change_changes_the_fingerprint(self) -> None:
        changed = catalog(
            [
                rule(
                    "in",
                    "input.uncached",
                    "0.0376",
                    tiers=[(200_000, "0.075")],
                    tier_basis=("input.",),
                ),
                rule("in-flex", "input.uncached", "0.01875", when={"service_tier": "flex"}),
                rule("out", "output.text", "0.3", end=T1),
                rule("out-2", "output.text", "0.25", start=T1),
            ],
            [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
        )
        assert catalog_fingerprint(changed) != catalog_fingerprint(SAMPLE)


class TestImportContractRejections:
    def test_json_float_prices_are_rejected_before_any_binary_conversion(self) -> None:
        text = dumps_catalog(SAMPLE).replace('"usd_per_block": "0.3"', '"usd_per_block": 0.3')
        with pytest.raises(SnapshotFormatError, match="decimal string"):
            loads_catalog(text)

    @pytest.mark.parametrize("constant", ["NaN", "Infinity"])
    def test_non_finite_json_constants_are_rejected(self, constant: str) -> None:
        text = dumps_catalog(SAMPLE).replace(
            '"unit_block": 1000000', f'"unit_block": {constant}', 1
        )
        with pytest.raises(SnapshotFormatError, match="not allowed"):
            loads_catalog(text)

    def test_duplicate_keys_are_rejected(self) -> None:
        text = dumps_catalog(SAMPLE).replace('"version": "1"', '"version": "1", "version": "2"')
        with pytest.raises(SnapshotFormatError, match="duplicate key"):
            loads_catalog(text)

    def test_tampered_content_fails_the_fingerprint(self) -> None:
        text = dumps_catalog(SAMPLE).replace('"usd_per_block": "0.3"', '"usd_per_block": "0.03"')
        with pytest.raises(SnapshotFormatError, match="fingerprint"):
            loads_catalog(text)

    @pytest.mark.parametrize(
        ("mutate", "path"),
        [
            (lambda d: d.update(extra=1), "$"),
            (lambda d: d["rules"][0].update(unexpected="x"), "$.rules[0]"),
            (lambda d: d["rules"][0].pop("unit_block"), "$.rules[0].unit_block"),
            (lambda d: d["rules"][0].update(unit_block="1000"), "$.rules[0].unit_block"),
            (lambda d: d["rules"][0].update(usd_per_block="1/3"), "$.rules[0].usd_per_block"),
            (lambda d: d["rules"][0].update(usd_per_block="-1"), "$.rules[0]"),
            (lambda d: d["rules"][0]["effective"].update(start="2026-01-01T00:00:00"), "start"),
            (lambda d: d["rules"][0]["provenance"].update(verification="trusted"), "verification"),
            (lambda d: d.update(format="other/1"), "$.format"),
            (lambda d: d.update(currency="EUR"), "currency"),
            (lambda d: d.update(layer="global"), "$.layer"),
            (lambda d: d["models"][0].update(aliases=["a", "a"]), "aliases"),
            (lambda d: d["sources"][0].pop("license"), "license"),
        ],
    )
    def test_schema_violations_name_their_json_path(self, mutate: Any, path: str) -> None:
        data = raw()
        del data["fingerprint"]
        mutate(data)
        with pytest.raises(SnapshotFormatError) as raised:
            load(data)
        assert path in str(raised.value)

    def test_catalog_level_ambiguity_is_rejected_on_import(self) -> None:
        data = raw()
        del data["fingerprint"]
        clone = dict(data["rules"][0], rule_id="in-dup")
        data["rules"].append(clone)
        with pytest.raises(SnapshotFormatError, match="overlapping effective periods"):
            load(data)

    def test_invalid_json_is_reported(self) -> None:
        with pytest.raises(SnapshotFormatError, match="invalid JSON"):
            loads_catalog("{")

    def test_encoding_has_no_float_values(self) -> None:
        def walk(node: object) -> None:
            assert not isinstance(node, float)
            if isinstance(node, dict):
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(encode_catalog(SAMPLE))
