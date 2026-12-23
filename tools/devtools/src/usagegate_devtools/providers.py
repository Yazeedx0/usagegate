import json
import re
import tomllib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from usagegate_core.pricing import SourceRef, dumps_catalog
from usagegate_core.pricing.upstream.genai_prices import import_genai_prices

CURATION: Final = "catalog/registry/providers.toml"
NATIVE: Final = "catalog/registry/native.json"
REGISTRY_ARTIFACT: Final = (
    "packages/usagegate-core/src/usagegate_core/data/provider_capabilities.json"
)
CATALOG_DIR: Final = "packages/usagegate-core/src/usagegate_core/data/catalogs"
MATRIX: Final = "docs/PROVIDER_MATRIX.md"
REPORT: Final = "catalog/reports/provider-catalogs.json"

# models.dev npm package → (native protocol, apis) reproduced by that endpoint.
_NPM_PROTOCOL: Final = {
    "@ai-sdk/openai-compatible": ("openai", ("chat.completions",)),
    "@ai-sdk/openai": ("openai", ("chat.completions",)),
    "@openrouter/ai-sdk-provider": ("openai", ("chat.completions",)),
    "@ai-sdk/anthropic": ("anthropic", ("messages",)),
}
_SDK: Final = {"openai": "openai", "anthropic": "anthropic", "google": "google-genai"}
_ID: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_DERIVED_LIMITS: Final = (
    "derived: reuses the native protocol's usage adapter, request shaper and bound profile",
    "no UsageGate experiment against this endpoint (bounds and usage are provisional)",
)


class RegistryBuildError(Exception):
    """The curation file or pinned inputs are inconsistent."""


@dataclass(slots=True)
class _Endpoint:
    id: str
    name: str
    kind: str
    protocol: str
    apis: tuple[str, ...]
    base_url: str | None
    doc: str | None
    evidence: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    sdk_client: str | None = None


def _models_dev_endpoints(
    files: Mapping[str, str], curation: Mapping[str, Any], revision: str
) -> dict[str, _Endpoint]:
    exclude = curation["exclude"]
    patterns = [re.compile(p) for p in exclude["patterns"]]
    excluded = set(exclude["ids"])
    kinds: Mapping[str, str] = curation.get("kinds", {})
    found: dict[str, _Endpoint] = {}
    for path, text in sorted(files.items()):
        parts = path.split("/")
        if len(parts) != 3 or parts[2] != "provider.toml":  # noqa: PLR2004
            continue
        pid = parts[1]
        data = tomllib.loads(text)
        npm, api = data.get("npm"), data.get("api")
        if npm not in _NPM_PROTOCOL or not isinstance(api, str) or not api:
            continue
        if pid in excluded or any(p.search(pid) for p in patterns):
            continue
        ug_id = pid.replace(".", "-")  # UsageGate ids are [a-z0-9_-] (also catalog file names)
        if not _ID.fullmatch(ug_id) or ug_id in found:
            raise RegistryBuildError(f"models.dev id {pid!r} has no unique UsageGate id")
        protocol, apis = _NPM_PROTOCOL[npm]
        found[ug_id] = _Endpoint(
            id=ug_id,
            name=str(data.get("name", pid)),
            kind=kinds.get(pid, "compatible"),
            protocol=protocol,
            apis=apis,
            base_url=api.rstrip("/"),
            doc=data.get("doc") if isinstance(data.get("doc"), str) else None,
            evidence=[f"models.dev {revision[:12]} providers/{pid}/provider.toml (npm {npm})"],
        )
    return found


def _curated(curation: Mapping[str, Any], docs: Mapping[str, str | None]) -> list[_Endpoint]:
    out = []
    for entry in curation.get("curated", []):
        pid = entry["id"]
        if not _ID.fullmatch(pid):
            raise RegistryBuildError(f"curated id {pid!r} is invalid")
        out.append(
            _Endpoint(
                id=pid,
                name=entry["name"],
                kind=entry["kind"],
                protocol=entry["protocol"],
                apis=tuple(entry["apis"]),
                base_url=entry.get("base_url"),
                doc=docs.get(pid),
                evidence=[entry["evidence"]],
                limitations=list(entry.get("limitations", [])),
                sdk_client=entry.get("sdk_client"),
            )
        )
    return out


def _capability(  # noqa: PLR0917 - one generated registry row from its six inputs
    endpoint: _Endpoint,
    api: str,
    native: Mapping[tuple[str, str], Mapping[str, Any]],
    priced: Mapping[str, int],
    dialects: Mapping[str, Mapping[str, Any]],
    verified_on: str,
) -> dict[str, Any]:
    base = native.get((endpoint.protocol, api))
    if base is None:
        raise RegistryBuildError(f"{endpoint.id}: no native protocol {endpoint.protocol}/{api}")
    models = priced.get(endpoint.id, 0)
    limitations = [*_DERIVED_LIMITS, *endpoint.limitations]
    evidence = list(endpoint.evidence)
    if models:
        evidence.append(f"genai-prices (pinned): {models} models, upstream_unverified")
    else:
        limitations.append("no builtin prices: configure an organization catalog or manual bound")
    if endpoint.sdk_client:
        evidence.append(f"SDK client: {endpoint.sdk_client}")
    dialect = dialects.get(endpoint.id, {})
    if dialect:
        evidence.append(str(dialect["evidence"]))
    entry: dict[str, Any] = {
        "provider": endpoint.id,
        "api": api,
        "name": endpoint.name,
        "kind": endpoint.kind,
        "protocol": endpoint.protocol,
        "sdk": _SDK[endpoint.protocol],
        "dimensions": list(base["dimensions"]),
        "usage": "provisional",
        "streaming": "unsupported" if base["streaming"] == "unsupported" else "provisional",
        "pricing": "provisional" if models else "unsupported",
        "upper_bound": "provisional",
        "strict_eligible": False,
        "sdk_integration": "provisional",
        "retry": "provisional",
        "evidence": evidence,
        "limitations": limitations,
        "verified_on": verified_on,
    }
    if endpoint.base_url:
        entry["base_url"] = endpoint.base_url
    if endpoint.doc:
        entry["doc"] = endpoint.doc
    if dialect:
        entry["ignored_usage_counters"] = list(dialect["ignored_usage_counters"])
    return entry


@dataclass(frozen=True, slots=True)
class RegistryOutput:
    files: Mapping[str, str]
    capabilities: tuple[Mapping[str, Any], ...]


def build_registry(
    root: Path,
    *,
    genai_raw: bytes,
    genai_source: SourceRef,
    genai_version: str,
    models_dev_files: Mapping[str, str],
    models_dev_revision: str,
    verified_at: datetime,
    native_models: Mapping[str, int],
) -> RegistryOutput:
    """Registry, per-provider catalogs and the compatibility matrix (offline, deterministic)."""
    with root.joinpath(CURATION).open("rb") as handle:
        curation = tomllib.load(handle)
    native_entries: list[dict[str, Any]] = json.loads(
        root.joinpath(NATIVE).read_text(encoding="utf-8")
    )["capabilities"]
    native = {(e["provider"], e["api"]): e for e in native_entries}
    native_ids = {e["provider"] for e in native_entries}

    endpoints = _models_dev_endpoints(models_dev_files, curation, models_dev_revision)
    docs: dict[str, str | None] = {}
    for path, text in models_dev_files.items():
        parts = path.split("/")
        if len(parts) == 3 and parts[2] == "provider.toml":  # noqa: PLR2004
            doc = tomllib.loads(text).get("doc")
            docs[parts[1]] = doc if isinstance(doc, str) else None
    for entry in _curated(curation, docs):
        if entry.id in endpoints:
            entry.evidence = endpoints[entry.id].evidence + entry.evidence
        endpoints[entry.id] = entry
    clash = native_ids & set(endpoints)
    if clash:
        raise RegistryBuildError(f"registry ids shadow native providers: {sorted(clash)}")

    pricing: Mapping[str, str] = curation["pricing"]
    unknown = sorted(set(pricing) - set(endpoints))
    if unknown:
        raise RegistryBuildError(f"pricing entries for unregistered providers: {unknown}")
    files: dict[str, str] = {}
    priced: dict[str, int] = {}
    report: dict[str, Any] = {}
    for pid in sorted(pricing):
        endpoint = endpoints[pid]
        dims = frozenset(
            d for api in endpoint.apis for d in native[(endpoint.protocol, api)]["dimensions"]
        )
        result = import_genai_prices(
            genai_raw,
            source=genai_source,
            catalog_id=f"builtin-{pid}",
            version=f"{genai_version}-{pid}",
            providers={pricing[pid]: pid},
            dimensions={pid: dims},
        )
        count = len(result.catalog.models)
        report[pid] = {
            "upstream": pricing[pid],
            "models": count,
            "rules": result.report.rules,
            "issues": Counter(i.code.value for i in result.report.issues),
        }
        if count:
            priced[pid] = count
            files[f"{CATALOG_DIR}/{pid}.json"] = dumps_catalog(result.catalog, compact=True)

    dialects: Mapping[str, Mapping[str, Any]] = curation.get("dialects", {})
    verified_on = verified_at.date().isoformat()
    capabilities: list[Mapping[str, Any]] = list(native_entries)
    capabilities.extend(
        _capability(endpoints[pid], api, native, priced, dialects, verified_on)
        for pid in sorted(endpoints)
        for api in endpoints[pid].apis
    )
    registry = {"capabilities": capabilities}
    files[REGISTRY_ARTIFACT] = json.dumps(registry, indent=1, sort_keys=True) + "\n"
    files[REPORT] = json.dumps(report, indent=2, sort_keys=True) + "\n"
    files[MATRIX] = _matrix(capabilities, {**native_models, **priced}, models_dev_revision)
    return RegistryOutput(files, tuple(capabilities))


_MATRIX_HEADER: Final = (
    "| Provider | id | API | Protocol | Pricing | Usage | Stream | SDK | Retry | Bound | Strict |"
)
_KIND_TITLE: Final = {
    "native": "Native providers",
    "cloud": "Native cloud platforms",
    "compatible": "Compatible inference platforms and gateways",
    "self_hosted": "Self-hosted runtimes",
}
_SHORT: Final = {
    "unsupported": "—",
    "provisional": "prov.",
    "documented": "doc.",
    "experimentally_verified": "**verified**",
}


def _matrix(capabilities: list[Mapping[str, Any]], priced: Mapping[str, int], revision: str) -> str:
    by_kind = Counter(str(c.get("kind", "native")) for c in capabilities)
    providers = {str(c["provider"]) for c in capabilities}
    lines = [
        "# Provider compatibility matrix",
        "",
        "Generated by `usagegate-devtools catalog build` from `catalog/registry/` and pinned",
        f"upstream data (models.dev `{revision[:12]}`, genai-prices). Do not edit by hand.",
        "",
        "Columns are independent evidence levels (see `capabilities.py`): **doc.** = implemented",
        "against official documentation or SDK source and tested against fixtures and the fake",
        "provider with the real SDK; **prov.** = implemented on assumptions no official source",
        "or UsageGate experiment confirms (derived from a native protocol); **verified** =",
        "confirmed by a recorded E4 experiment; — = unsupported.",
        "",
        "- *Pricing*: builtin prices (number of priced models). Builtin prices are",
        "  `upstream_unverified`; organizations can override with their own catalog.",
        "- *Usage*: provider usage extraction. *Stream*: streamed usage. *SDK*: guarded calls",
        "  through the official Python SDK. *Retry*: UsageGate-owned retry semantics.",
        "- *Bound*: admission upper bound. *Strict*: eligible for strict budgets — **no provider",
        "  is strict-eligible until E4 verifies its bound profile** (gate G3).",
        "",
        f"{len(providers)} providers, {len(capabilities)} provider endpoints: "
        + ", ".join(f"{by_kind[k]} {k.replace('_', '-')}" for k in _KIND_TITLE if by_kind[k])
        + ".",
        "",
    ]
    for kind, title in _KIND_TITLE.items():
        rows = [c for c in capabilities if str(c.get("kind", "native")) == kind]
        if not rows:
            continue
        lines += [
            f"## {title}",
            "",
            _MATRIX_HEADER,
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for c in sorted(rows, key=lambda r: (str(r["provider"]), str(r["api"]))):
            pid = str(c["provider"])
            models = priced.get(pid)
            pricing = _SHORT[str(c["pricing"])] + (f" ({models})" if models else "")
            name = str(c.get("name", pid)).replace("|", "/")
            lines.append(
                f"| {name} | `{pid}` | {c['api']} | {c.get('protocol') or pid} | {pricing} | "
                f"{_SHORT[str(c['usage'])]} | {_SHORT[str(c['streaming'])]} | "
                f"{_SHORT[str(c.get('sdk_integration', 'unsupported'))]} | "
                f"{_SHORT[str(c.get('retry', 'unsupported'))]} | "
                f"{_SHORT[str(c['upper_bound'])]} | {'yes' if c['strict_eligible'] else 'no'} |"
            )
        lines.append("")
    return "\n".join(lines)
