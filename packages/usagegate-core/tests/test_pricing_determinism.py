import os
import subprocess
import sys

import pytest
from catalog_fixtures import T1, catalog, multiplier, rule

from usagegate_core.pricing import dumps_catalog

CHILD = """
import json, sys
from datetime import datetime
from usagegate_core.pricing import (
    BillableUsage, CatalogStack, PricingContext, catalog_fingerprint, loads_catalog,
)
catalog = loads_catalog(sys.stdin.read())
stack = CatalogStack(catalog)
charge = stack.price(
    BillableUsage.of({"input.uncached": 123457, "output.text": 98765, "input.cache_read": 5}),
    PricingContext.of("acme-ai", "m1", datetime.fromisoformat("2026-08-01T00:00:00+00:00"),
                      {"batch": "true", "service_tier": "flex"}),
)
print(catalog_fingerprint(catalog))
print(json.dumps(charge.record().to_json_dict(), sort_keys=True))
"""

SNAPSHOT = dumps_catalog(
    catalog(
        [
            rule("in", "input.uncached", "3", tiers=[(100_000, "6")], tier_basis=("input.",)),
            rule("in-flex", "input.uncached", "1.5", when={"service_tier": "flex"}),
            rule("cache", "input.cache_read", "0.3"),
            rule("out", "output.text", "15", end=T1),
            rule("out-2", "output.text", "12", start=T1),
        ],
        [
            multiplier("batch", "batch", "0.5", when={"batch": "true"}),
            multiplier("contract", "contract", "0.9", applies_to=("output.",)),
        ],
    )
)


@pytest.mark.invariant("M8")
def test_identical_output_under_different_hash_seeds() -> None:
    outputs = set()
    for seed in ("0", "1", "12345"):
        result = subprocess.run(  # noqa: S603 - fixed interpreter and script
            [sys.executable, "-c", CHILD],
            input=SNAPSHOT,
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        outputs.add(result.stdout)
    assert len(outputs) == 1
