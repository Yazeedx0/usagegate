import json
from decimal import Decimal
from pathlib import Path

import pytest

from usagegate_devtools import catalog

REPO = Path(__file__).resolve().parents[3]


def test_filtered_litellm_keeps_only_mapped_routes_and_exact_decimals() -> None:
    raw = json.dumps(
        {
            "sample_spec": {"litellm_provider": "x"},
            "gpt-x": {
                "litellm_provider": "openai",
                "input_cost_per_token": 2.5e-06,
                "max_tokens": 4096,
            },
            "bedrock/y": {"litellm_provider": "bedrock", "input_cost_per_token": 1e-06},
        }
    ).encode()
    filtered = json.loads(catalog._filter_litellm(raw))
    assert list(filtered) == ["gpt-x"]
    assert filtered["gpt-x"]["input_cost_per_token"] == "0.0000025"
    assert Decimal(filtered["gpt-x"]["input_cost_per_token"]) == Decimal("2.5e-06")
    assert filtered["gpt-x"]["max_tokens"] == 4096


def test_tampered_upstream_file_is_refused(tmp_path: Path) -> None:
    sources = catalog.load_sources(REPO)
    genai = sources["genai-prices"]
    target = tmp_path / catalog.UPSTREAM_DIR / genai.key
    target.mkdir(parents=True)
    (target / "data.json").write_bytes(b'{"units": {}, "providers": []}')
    with pytest.raises(catalog.CatalogBuildError, match="sha256"):
        catalog._read_verified(tmp_path, genai, "data.json")
    with pytest.raises(catalog.CatalogBuildError, match="not pinned"):
        catalog._read_verified(tmp_path, genai, "other.json")


def test_committed_catalog_artifacts_are_reproducible_offline() -> None:
    output = catalog.build(REPO)
    assert catalog.stale_artifacts(REPO, output) == []
    assert set(output.files) >= {
        catalog.CATALOG_ARTIFACT,
        catalog.PACKAGE_NOTICE,
        catalog.REPO_NOTICE,
    }
    assert "MIT" in output.files[catalog.PACKAGE_NOTICE]
