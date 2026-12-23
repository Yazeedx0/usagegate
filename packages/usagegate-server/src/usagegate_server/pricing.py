import asyncio
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Generic, TypeVar
from uuid import UUID

from usagegate_core.bounds import (
    CostEnvelope,
    UnboundedRequestError,
    builtin_profiles,
    compile_envelope,
    envelope_class,
)
from usagegate_core.bounds.envelope import EnvelopeClass
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.pricing import CatalogStack, PriceCatalog, builtin_catalog_for, loads_catalog
from usagegate_core.pricing.builtin import provider_catalog_ids
from usagegate_server.db.errors import PricesChangedError, RequestRejectedError
from usagegate_server.db.fairness import FairPool
from usagegate_server.db.prices import active, snapshot, store_envelope

# The prices of every organization, in memory (one book per API process).
#
# Everything here is immutable and named by what it contains: catalogs by fingerprint, envelopes
# by catalogs and request class. The only thing that can be out of date is which catalogs an
# organization has active. That is never trusted: the transaction that reserves or stores a charge
# compares the revision (migration 0025), and a mismatch comes back here as `forget`. So there is
# no invalidation between processes, and no query to ask whether the cache is current.

ATTEMPTS: Final = 3
"""How often a computation is repeated because prices changed meanwhile."""
_ORGANIZATIONS: Final = 4_096
_CATALOGS: Final = 8
_STACKS: Final = 64
_ENVELOPES: Final = 4_096
_STORED: Final = 16_384

K = TypeVar("K")
V = TypeVar("V")


class _Recent(Generic[K, V]):
    """At most ``size`` entries; the least recently used one goes first."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._entries: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> V | None:
        found = self._entries.get(key)
        if found is not None:
            self._entries.move_to_end(key)
        return found

    def put(self, key: K, value: V) -> V:
        self._entries[key] = value
        self._entries.move_to_end(key)
        if len(self._entries) > self._size:
            self._entries.popitem(last=False)
        return value

    def drop(self, key: K) -> None:
        self._entries.pop(key, None)


@dataclass(frozen=True, slots=True)
class Prices:
    """Which catalogs an organization has active. ``None`` means the ones of this release."""

    revision: str
    builtin: str | None = None
    organization: str | None = None


class UnboundedError(RequestRejectedError):
    """No acceptable upper bound exists for a measured request: its model or a price is unknown,
    or a VERIFIED bound is required and something in the request is not covered."""

    code = "unbounded_request"

    def __init__(self, reasons: tuple[str, ...], detail: str = "") -> None:
        self.reasons = reasons
        super().__init__("; ".join(filter(None, (detail, *reasons))))


def layered(
    provider: str, builtin: PriceCatalog | None, organization: PriceCatalog | None
) -> CatalogStack:
    """What prices one shipped provider (``""``: any other). An activated catalog that does not
    list the provider leaves it to the catalog of this release."""
    if builtin is None or (provider and not any(m.provider == provider for m in builtin.models)):
        builtin = builtin_catalog_for(provider or "openai")
    return CatalogStack(builtin, organization)


class PriceBook:
    def __init__(
        self, pool: FairPool, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._pool = pool
        self._now = now
        self._profiles = builtin_profiles()
        self._prices: _Recent[UUID, Prices] = _Recent(_ORGANIZATIONS)
        self._catalogs: _Recent[str, PriceCatalog] = _Recent(_CATALOGS)
        self._stacks: _Recent[tuple[str, str | None, str | None], CatalogStack] = _Recent(_STACKS)
        self._envelopes: _Recent[tuple[str | None, str | None, EnvelopeClass], CostEnvelope] = (
            _Recent(_ENVELOPES)
        )
        self._stored: _Recent[tuple[UUID, str], bool] = _Recent(_STORED)
        self._loading = asyncio.Lock()

    async def prices(self, org: UUID) -> Prices:
        known = self._prices.get(org)
        if known is not None:
            return known
        rows = await active(self._pool, org)
        layers = [rows.get(layer) for layer in ("builtin", "organization")]
        return self._prices.put(
            org,
            Prices(
                ".".join(str(row["version"] if row else 0) for row in layers),
                *(row["fingerprint"] if row else None for row in layers),
            ),
        )

    def forget(self, org: UUID) -> None:
        """The database has another revision than the one that was used."""
        self._prices.drop(org)

    async def stack(self, org: UUID, prices: Prices, provider: str) -> CatalogStack:
        """What prices one provider. Unknown providers share one stack: the name comes from the
        client and must not grow the cache."""
        shipped = provider if provider in provider_catalog_ids() else ""
        key = (shipped, prices.builtin, prices.organization)
        found = self._stacks.get(key)
        if found is not None:
            return found
        async with self._loading:
            found = self._stacks.get(key)
            if found is not None:
                return found
            base = organization = None
            if prices.builtin is not None:
                base = await self._catalog(org, "builtin", prices.builtin)
            if prices.organization is not None:
                organization = await self._catalog(org, "organization", prices.organization)
            return self._stacks.put(
                key, await asyncio.to_thread(layered, shipped, base, organization)
            )

    async def envelope(
        self, org: UUID, prices: Prices, measurement: RequestMeasurement
    ) -> CostEnvelope:
        """The bound of this class of requests, computed once and then only looked up."""
        now = self._now()
        key = (prices.builtin, prices.organization, envelope_class(measurement))
        envelope = self._envelopes.get(key)
        if envelope is None or not envelope.covers(measurement, now):
            stack = await self.stack(org, prices, measurement.provider)
            try:
                envelope = await asyncio.to_thread(
                    compile_envelope, measurement, stack=stack, profiles=self._profiles, at=now
                )
            except UnboundedRequestError as error:
                raise UnboundedError(error.reasons) from error
            self._envelopes.put(key, envelope)
        if self._stored.get((org, envelope.envelope_id)) is None:
            await store_envelope(self._pool, org, envelope)
            self._stored.put((org, envelope.envelope_id), value=True)
        return envelope

    async def _catalog(self, org: UUID, layer: str, fingerprint: str) -> PriceCatalog:
        found = self._catalogs.get(fingerprint)
        if found is not None:
            return found
        content = await snapshot(self._pool, org, layer, fingerprint)
        if content is None:
            self.forget(org)
            raise PricesChangedError("another catalog was activated")
        return self._catalogs.put(fingerprint, await asyncio.to_thread(loads_catalog, content))
