import hashlib
import json
import time
import tomllib
import urllib.request
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

from usagegate_core.pricing import (
    CatalogStack,
    PricingError,
    SourceRef,
    cross_check,
    dumps_catalog,
)
from usagegate_core.pricing.upstream.discrepancies import classify_discrepancies
from usagegate_core.pricing.upstream.genai_prices import import_genai_prices
from usagegate_core.pricing.upstream.litellm import PROVIDERS as LITELLM_PROVIDERS
from usagegate_core.pricing.upstream.litellm import import_litellm
from usagegate_core.pricing.upstream.models_dev import import_models_dev
from usagegate_core.pricing.upstream.report import ImportResult
from usagegate_devtools.providers import CATALOG_DIR, build_registry

SOURCES_FILE: Final = "catalog/sources.toml"
UPSTREAM_DIR: Final = "catalog/upstream"
REPORTS_DIR: Final = "catalog/reports"
CATALOG_ARTIFACT: Final = "packages/usagegate-core/src/usagegate_core/data/builtin_catalog.json"
PACKAGE_NOTICE: Final = "packages/usagegate-core/src/usagegate_core/data/NOTICE"
REPO_NOTICE: Final = "NOTICE"
CROSS_CHECK_AT: Final = "cross_check_at"
_TIMEOUT_SECONDS: Final = 60
_ATTEMPTS: Final = 3
_BACKOFF_SECONDS: Final = 2
_RAW: Final = "https://raw.githubusercontent.com/{repo}/{revision}/{path}"
_TREE: Final = "https://api.github.com/repos/{repo}/git/trees/{revision}?recursive=1"


class CatalogBuildError(Exception):
    """Pinned inputs are missing, tampered with, or inconsistent."""


@dataclass(frozen=True, slots=True)
class Source:
    key: str
    name: str
    repository: str
    revision: str
    published_at: datetime
    retrieved_at: datetime
    license: str
    files: Mapping[str, str]
    """Stored path (relative to catalog/upstream/<key>/) → "sha256:<hex>"."""

    def ref(self, uri_path: str) -> SourceRef:
        return SourceRef(
            source_id=self.key,
            name=self.name,
            uri=f"https://github.com/{self.repository}/blob/{self.revision}/{uri_path}",
            revision=self.revision,
            license=self.license,
            retrieved_at=self.retrieved_at,
            upstream_published_at=self.published_at,
        )


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def load_sources(root: Path) -> dict[str, Source]:
    with root.joinpath(SOURCES_FILE).open("rb") as handle:
        raw = tomllib.load(handle)
    sources: dict[str, Source] = {}
    for key, entry in raw.items():
        if key == CROSS_CHECK_AT:
            continue
        sources[key] = Source(
            key=key,
            name=entry["name"],
            repository=entry["repository"],
            revision=entry["revision"],
            published_at=datetime.fromisoformat(entry["published_at"]),
            retrieved_at=datetime.fromisoformat(entry["retrieved_at"]),
            license=entry["license"],
            files=dict(entry.get("files", {})),
        )
    return sources


def _read_verified(root: Path, source: Source, path: str) -> bytes:
    expected = source.files.get(path)
    if expected is None:
        raise CatalogBuildError(f"{source.key}: {path} is not pinned in {SOURCES_FILE}")
    data = root.joinpath(UPSTREAM_DIR, source.key, path).read_bytes()
    if _sha256(data) != expected:
        raise CatalogBuildError(f"{source.key}: {path} does not match its pinned sha256")
    return data


# ----------------------------------------------------------------------------- fetch (network)


def _download(url: str) -> bytes:
    """HTTPS GET with a bounded retry (fetch command only; never used while pricing)."""
    if not url.startswith("https://"):
        raise CatalogBuildError(f"refusing non-https URL {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "usagegate-catalog-fetch"})  # noqa: S310
    for attempt in range(_ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:  # noqa: S310
                data: bytes = response.read()
        except OSError:
            if attempt == _ATTEMPTS - 1:
                raise
            time.sleep(_BACKOFF_SECONDS * 2**attempt)
        else:
            return data
    raise CatalogBuildError(f"unreachable: {url}")


def _filter_litellm(raw: bytes) -> bytes:
    """Keep only routes UsageGate maps; re-encode numbers as exact decimal strings."""
    data = json.loads(raw, parse_float=Decimal)
    kept = {
        key: value
        for key, value in data.items()
        if isinstance(value, dict) and value.get("litellm_provider") in LITELLM_PROVIDERS
    }

    def exact(value: object) -> str:
        if isinstance(value, Decimal):
            return str(value)
        raise TypeError(type(value).__name__)

    return (json.dumps(kept, sort_keys=True, indent=1, default=exact) + "\n").encode()


def _toml_string(value: str) -> str:
    return json.dumps(value)


def write_sources(root: Path, sources: Mapping[str, Source], cross_check_at: datetime) -> None:
    lines = [
        "# Pinned upstream pricing sources (ADR-0016).",
        "# Written by `usagegate-devtools catalog fetch`; `catalog build` refuses files whose",
        "# sha256 differs. Revisions are immutable commit SHAs.",
        "# published_at = upstream commit date; retrieved_at = UsageGate ingestion time.",
        f"{CROSS_CHECK_AT} = {_toml_string(cross_check_at.isoformat())}",
        "",
    ]
    for source in sources.values():
        lines += [
            f"[{source.key}]",
            f"name = {_toml_string(source.name)}",
            f"repository = {_toml_string(source.repository)}",
            f"revision = {_toml_string(source.revision)}",
            f"published_at = {_toml_string(source.published_at.isoformat())}",
            f"retrieved_at = {_toml_string(source.retrieved_at.isoformat())}",
            f"license = {_toml_string(source.license)}",
            "",
            f"[{source.key}.files]",
            *(
                f"{_toml_string(path)} = {_toml_string(digest)}"
                for path, digest in sorted(source.files.items())
            ),
            "",
        ]
    root.joinpath(SOURCES_FILE).write_text("\n".join(lines), encoding="utf-8")


def fetch(root: Path) -> list[str]:
    """Download every pinned file (network). Records retrieval time and sha256 hashes."""
    sources = load_sources(root)
    with root.joinpath(SOURCES_FILE).open("rb") as handle:
        cross_check_at = datetime.fromisoformat(tomllib.load(handle)[CROSS_CHECK_AT])
    retrieved_at = datetime.now(UTC).replace(microsecond=0)
    updated: dict[str, Source] = {}
    lines: list[str] = []
    for source in sources.values():
        target = root.joinpath(UPSTREAM_DIR, source.key)
        files: dict[str, bytes] = {}
        files["LICENSE"] = _download(
            _RAW.format(repo=source.repository, revision=source.revision, path="LICENSE")
        )
        if source.key == "genai-prices":
            path = "prices/new_data/v3/data.json"
            files["data.json"] = _download(
                _RAW.format(repo=source.repository, revision=source.revision, path=path)
            )
        elif source.key == "litellm":
            path = "model_prices_and_context_window.json"
            raw = _download(
                _RAW.format(repo=source.repository, revision=source.revision, path=path)
            )
            files["model_prices.filtered.json"] = _filter_litellm(raw)
            lines.append(f"litellm: original {path} {_sha256(raw)}")
        elif source.key == "models-dev":
            tree = json.loads(
                _download(_TREE.format(repo=source.repository, revision=source.revision))
            )
            for item in tree["tree"]:
                p = item["path"]
                parts = p.split("/")
                native_model = (
                    p.endswith(".toml")
                    and parts[:1] == ["providers"]
                    and parts[1] in {"openai", "anthropic", "google"}
                    and "/models/" in p
                )
                # Every provider's endpoint metadata feeds the provider registry (M6).
                provider_file = parts[0] == "providers" and parts[2:] == ["provider.toml"]
                if native_model or provider_file:
                    files[p] = _download(
                        _RAW.format(repo=source.repository, revision=source.revision, path=p)
                    )
        for path, data in files.items():
            destination = target.joinpath(path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            lines.append(f"{source.key}: {path} {_sha256(data)}")
        updated[source.key] = Source(
            key=source.key,
            name=source.name,
            repository=source.repository,
            revision=source.revision,
            published_at=source.published_at,
            retrieved_at=retrieved_at,
            license=source.license,
            files={path: _sha256(data) for path, data in files.items()},
        )
    write_sources(root, updated, cross_check_at)
    return lines


# ----------------------------------------------------------------------------- build (offline)


@dataclass(frozen=True, slots=True)
class BuildOutput:
    files: Mapping[str, str]
    """Repository-relative path → exact file content."""
    primary: ImportResult


def _cross_check(
    primary: ImportResult, references: list[ImportResult], at: datetime
) -> dict[str, object]:
    per_reference: dict[str, object] = {}
    for result in references:
        mismatches: list[dict[str, object]] = []
        missing = 0
        seen: set[tuple[str, str, str, tuple[tuple[str, str], ...]]] = set()
        for catalog in result.comparison_catalogs():
            compared = {(m.provider, m.model) for m in catalog.models}
            found = [
                d
                for d in cross_check(primary.catalog, [catalog], at=at)
                if (d.provider, d.model) in compared
            ]
            missing_here = [d for d in found if d.reference is None]
            classified = classify_discrepancies(found, primary.catalog, at=at)
            for d in missing_here:
                key = (d.provider, d.model, d.dimension, tuple(sorted(d.when)))
                if key not in seen:
                    seen.add(key)
                    missing += 1
            for item in classified:
                d = item.discrepancy
                key = (d.provider, d.model, d.dimension, tuple(sorted(d.when)))
                if key in seen or d.reference is None:
                    continue
                seen.add(key)
                mismatches.append(
                    {
                        "provider": d.provider,
                        "model": d.model,
                        "dimension": d.dimension,
                        "when": dict(sorted(d.when)),
                        "primary_nano_per_unit": str(d.primary.base),
                        "primary_tiers": [[a, str(p)] for a, p in d.primary.tiers],
                        "reference_nano_per_unit": str(d.reference.base),
                        "reference_tiers": [[a, str(p)] for a, p in d.reference.tiers],
                        "probable_cause": item.cause.value,
                        "evidence": item.evidence,
                        "status": "unresolved",
                    }
                )
        mismatches.sort(
            key=lambda m: (str(m["provider"]), str(m["model"]), str(m["dimension"]), str(m["when"]))
        )
        causes = Counter(str(m["probable_cause"]) for m in mismatches)
        per_reference[result.report.source_id] = {
            "mismatches": len(mismatches),
            "missing_in_reference": missing,
            # Probable causes are evidence for human review only. No price is changed, and
            # agreement or majority never upgrades verification (ADR-0016).
            "by_probable_cause": dict(sorted(causes.items())),
            "unresolved": len(mismatches),
            "details": mismatches,
        }
    return {
        "at": at.isoformat(),
        "primary": primary.catalog.catalog_id,
        "references": per_reference,
    }


def _notice(sources: Mapping[str, Source], root: Path, keys: list[str]) -> str:
    parts = [
        "UsageGate\nCopyright the UsageGate authors. Licensed under the Apache License 2.0.\n",
        (
            "This product includes pricing data derived from the third-party works below.\n"
            "Prices are imported as upstream-unverified data (see docs/PRICING.md, ADR-0016).\n"
        ),
    ]
    for key in keys:
        source = sources[key]
        license_text = _read_verified(root, source, "LICENSE").decode()
        parts.append(
            f"\n--- {source.name}\n"
            f"Source: https://github.com/{source.repository} at revision {source.revision}\n"
            f"License: {source.license}\n\n{license_text.strip()}\n"
        )
    return "".join(parts)


def build(root: Path) -> BuildOutput:
    """Regenerate all catalog artifacts from pinned, hash-verified upstream files (no network)."""
    sources = load_sources(root)
    with root.joinpath(SOURCES_FILE).open("rb") as handle:
        at = datetime.fromisoformat(tomllib.load(handle)[CROSS_CHECK_AT])
    genai = sources["genai-prices"]
    primary = import_genai_prices(
        _read_verified(root, genai, "data.json"),
        source=genai.ref("prices/new_data/v3/data.json"),
        catalog_id="builtin",
        version=f"genai-prices-{genai.revision[:12]}",
    )
    stack = CatalogStack(primary.catalog)

    def resolve(provider: str, name: str) -> str | None:
        try:
            return stack.resolve_model(provider, name)
        except PricingError:
            return None

    litellm = sources["litellm"]
    litellm_result = import_litellm(
        _read_verified(root, litellm, "model_prices.filtered.json"),
        source=litellm.ref("model_prices_and_context_window.json"),
        resolve=resolve,
    )
    models_dev = sources["models-dev"]
    toml_files = {
        path: _read_verified(root, models_dev, path).decode()
        for path in sorted(models_dev.files)
        if path.endswith(".toml") and "/models/" in path
    }
    models_dev_result = import_models_dev(
        toml_files, source=models_dev.ref("providers"), resolve=resolve
    )

    def report(result: ImportResult) -> str:
        return json.dumps(result.report.to_json_dict(), indent=2, sort_keys=True) + "\n"

    cross = _cross_check(primary, [litellm_result, models_dev_result], at)
    registry = build_registry(
        root,
        genai_raw=_read_verified(root, genai, "data.json"),
        genai_source=genai.ref("prices/new_data/v3/data.json"),
        genai_version=f"genai-prices-{genai.revision[:12]}",
        models_dev_files={
            path: _read_verified(root, models_dev, path).decode()
            for path in sorted(models_dev.files)
            if path.endswith("/provider.toml")
        },
        models_dev_revision=models_dev.revision,
        verified_at=at,
        native_models=Counter(m.provider for m in primary.catalog.models),
    )
    files = {
        CATALOG_ARTIFACT: dumps_catalog(primary.catalog, compact=True),
        f"{REPORTS_DIR}/import-genai-prices.json": report(primary),
        f"{REPORTS_DIR}/import-litellm.json": report(litellm_result),
        f"{REPORTS_DIR}/import-models-dev.json": report(models_dev_result),
        f"{REPORTS_DIR}/cross-check.json": json.dumps(cross, indent=2, sort_keys=True) + "\n",
        PACKAGE_NOTICE: _notice(sources, root, ["genai-prices"]),
        REPO_NOTICE: _notice(sources, root, ["genai-prices", "litellm", "models-dev"]),
        **registry.files,
    }
    return BuildOutput(files, primary)


def _orphans(root: Path, output: BuildOutput) -> list[str]:
    """Generated per-provider catalogs that a rebuild no longer produces."""
    directory = root.joinpath(CATALOG_DIR)
    if not directory.is_dir():
        return []
    present = {f"{CATALOG_DIR}/{p.name}" for p in directory.glob("*.json")}
    return sorted(present - set(output.files))


def write(root: Path, output: BuildOutput) -> None:
    for path in _orphans(root, output):
        root.joinpath(path).unlink()
    for path, content in output.files.items():
        target = root.joinpath(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def stale_artifacts(root: Path, output: BuildOutput) -> list[str]:
    """Committed artifacts that differ from a fresh offline rebuild (reproducibility gate)."""
    stale: list[str] = _orphans(root, output)
    for path, content in output.files.items():
        target = root.joinpath(path)
        if not target.is_file() or target.read_text(encoding="utf-8") != content:
            stale.append(path)
    return stale
