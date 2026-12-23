import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from usagegate_core.capabilities import (
    CapabilityError,
    Kind,
    Level,
    builtin_capabilities,
    load_capabilities,
)
from usagegate_core.pricing import builtin_catalog, catalog_fingerprint

REPO = Path(__file__).resolve().parents[3]


def test_registry_loads_and_claims_no_experimental_verification() -> None:
    capabilities = builtin_capabilities()
    natives = [c for c in capabilities if c.kind is Kind.NATIVE]
    assert {(c.provider, c.api) for c in natives} == {
        ("openai", "chat.completions"),
        ("openai", "responses"),
        ("openai", "embeddings"),
        ("anthropic", "messages"),
        ("google", "generate_content"),
    }
    assert not any(c.strict_eligible for c in capabilities)
    levels = {c.usage for c in capabilities} | {c.upper_bound for c in capabilities}
    assert Level.EXPERIMENTALLY_VERIFIED not in levels


def test_derived_providers_never_claim_more_than_provisional() -> None:
    """M6 registry: endpoints that reuse a native protocol inherit no native evidence."""
    derived = [c for c in builtin_capabilities() if c.kind is not Kind.NATIVE]
    assert len({c.provider for c in derived}) >= 250
    for c in derived:
        assert c.protocol in {"openai", "anthropic", "google"}
        for level in (c.usage, c.streaming, c.upper_bound, c.sdk_integration, c.retry):
            assert level in {Level.PROVISIONAL, Level.UNSUPPORTED}, (c.provider, c.api)
        assert c.pricing in {Level.PROVISIONAL, Level.UNSUPPORTED}
        assert not c.strict_eligible


def test_strict_eligibility_requires_verified_bounds() -> None:
    entry = {
        "provider": "openai",
        "api": "x",
        "usage": "documented",
        "streaming": "documented",
        "dimensions": ["input.text"],
        "pricing": "provisional",
        "upper_bound": "provisional",
        "strict_eligible": True,
        "evidence": [],
        "limitations": [],
        "verified_on": "2026-12-20",
    }
    with pytest.raises(CapabilityError):
        load_capabilities(json.dumps({"capabilities": [entry]}))
    with pytest.raises(CapabilityError):
        load_capabilities(
            json.dumps(
                {"capabilities": [{**entry, "strict_eligible": False, "dimensions": ["bogus"]}]}
            )
        )


def test_providers_document_lists_every_capability() -> None:
    text = (REPO / "docs" / "PROVIDERS.md").read_text()
    matrix = (REPO / "docs" / "PROVIDER_MATRIX.md").read_text()
    for capability in builtin_capabilities():
        if capability.kind is Kind.NATIVE:
            assert f"`{capability.provider}` / `{capability.api}`" in text
        assert f"| `{capability.provider}` | {capability.api} |" in matrix


def test_builtin_catalog_matches_its_import_report() -> None:
    catalog = builtin_catalog()
    report = json.loads((REPO / "catalog" / "reports" / "import-genai-prices.json").read_text())
    assert len(catalog.rules) == report["rules"]
    assert catalog_fingerprint(catalog) == catalog_fingerprint(builtin_catalog())
    assert {r.provenance.verification.value for r in catalog.rules} == {"upstream_unverified"}


def test_financial_core_imports_no_provider_sdk_or_network_module() -> None:
    script = (
        "import sys, usagegate_core.money, usagegate_core.usage, usagegate_core.pricing, "
        "usagegate_core.providers, usagegate_core.bounds, usagegate_core.capabilities, "
        "usagegate_core.pricing.upstream.genai_prices, usagegate_core.pricing.upstream.litellm, "
        "usagegate_core.pricing.upstream.models_dev\n"
        "from usagegate_core.pricing import builtin_catalog; builtin_catalog()\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
        "{'openai','anthropic','google','httpx','requests','urllib3','socket','ssl','http'} "
        "or m in {'urllib.request'})\n"
        "print(','.join(bad))"
    )
    command = [sys.executable, "-c", script]
    result = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603
    assert result.stdout.strip() == ""


# sha256 of https://www.apache.org/licenses/LICENSE-2.0.txt (retrieved 2026-12-20, 11,358 bytes).
APACHE_2_0_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"


def test_license_files_are_the_official_unmodified_apache_text() -> None:
    for path in ("LICENSE", "packages/usagegate-core/LICENSE", "tools/devtools/LICENSE"):
        assert hashlib.sha256((REPO / path).read_bytes()).hexdigest() == APACHE_2_0_SHA256, path
    notice = (REPO / "packages/usagegate-core/src/usagegate_core/data/NOTICE").read_text()
    assert "Apache License 2.0" in notice
    assert "MIT" in notice
