from functools import lru_cache

from usagegate_core.pricing import CatalogStack, PriceCatalog, loads_catalog
from usagegate_core.pricing.builtin import provider_catalog_ids
from usagegate_server.pricing import layered

# Bounded cache of immutable snapshots. Activation validates each possible layer pairing.


@lru_cache(maxsize=4)
def parse(snapshot: str) -> PriceCatalog:
    return loads_catalog(snapshot)


@lru_cache(maxsize=16)
def stack(provider: str, builtin: str | None, organization: str | None) -> CatalogStack:
    return layered(
        provider,
        parse(builtin) if builtin else None,
        parse(organization) if organization else None,
    )


def validate_pair(builtin: str | None, organization: str | None) -> None:
    stack("", builtin, organization)
    if organization:
        for provider in provider_catalog_ids():
            stack(provider, builtin, organization)
