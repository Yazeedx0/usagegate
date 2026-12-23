import re
from functools import cache
from importlib import resources
from typing import Final

from usagegate_core.pricing.catalog import PriceCatalog
from usagegate_core.pricing.snapshot import loads_catalog

NATIVE_PROVIDERS: Final = frozenset({"openai", "anthropic", "google"})
"""Providers priced by the main builtin catalog; every other provider has its own file."""
_PROVIDER_FILE: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@cache
def builtin_catalog() -> PriceCatalog:
    """The shipped builtin catalog (generated offline from pinned genai-prices v3 data).

    Loaded once per process from package data; no network access. Prices are
    ``upstream_unverified`` (ADR-0016): adequate for estimates and non-strict holds, never
    sufficient on their own for strict budgets.
    """
    text = (
        resources.files("usagegate_core")
        .joinpath("data", "builtin_catalog.json")
        .read_text("utf-8")
    )
    return loads_catalog(text)


def builtin_catalog_for(provider: str) -> PriceCatalog:
    """The builtin catalog that prices ``provider``.

    OpenAI-compatible and cloud providers have one catalog file each
    (``data/catalogs/<provider>.json``, same pinned genai-prices source), loaded lazily so a
    process only parses the providers it uses. A provider without a file falls back to the
    main catalog, which then reports its models as unknown (never priced at zero).
    """
    if provider in NATIVE_PROVIDERS or not _PROVIDER_FILE.fullmatch(provider):
        return builtin_catalog()
    if provider not in provider_catalog_ids():
        return builtin_catalog()
    return _provider_catalog(provider)


@cache
def provider_catalog_ids() -> frozenset[str]:
    """Providers with their own builtin catalog file (bounded: the shipped files only)."""
    folder = resources.files("usagegate_core").joinpath("data", "catalogs")
    if not folder.is_dir():
        return frozenset()
    return frozenset(
        entry.name.removesuffix(".json")
        for entry in folder.iterdir()
        if entry.name.endswith(".json")
    )


@cache
def _provider_catalog(provider: str) -> PriceCatalog:
    path = resources.files("usagegate_core").joinpath("data", "catalogs", f"{provider}.json")
    return loads_catalog(path.read_text("utf-8"))
