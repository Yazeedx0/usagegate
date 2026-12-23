from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from usagegate_core.admission import BoundQuality
from usagegate_core.bounds.envelope import (
    CostEnvelope,
    UnboundedRequestError,
    bound_measurement,
    compile_envelope,
)
from usagegate_core.bounds.profiles import ProfileRegistry
from usagegate_core.bounds.requests import measure_request
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.money import ExactNano, NanoUSD
from usagegate_core.pricing.engine import CatalogRef, CatalogStack


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundQuote:
    """The maximum supported billable exposure of one provider attempt, with its evidence."""

    provider: str
    api: str
    model_requested: str
    model: str
    at: datetime
    input_tokens_bound: int
    output_tokens_bound: int
    exact: ExactNano
    hold: NanoUSD
    """R-a: ``exact`` rounded up to nano-USD."""
    quality: BoundQuality
    catalogs: tuple[CatalogRef, ...]
    profiles: tuple[str, ...]
    worst_case: str
    """The execution attributes and token classes that cost the most."""
    reasons: tuple[str, ...]
    """Why the quote is not VERIFIED (empty when it is)."""
    measurement: RequestMeasurement
    envelope: CostEnvelope


def quote_bound(
    request: Mapping[str, object],
    *,
    provider: str,
    api: str,
    stack: CatalogStack,
    profiles: ProfileRegistry,
    at: datetime,
    strict: bool,
    protocol: str | None = None,
) -> BoundQuote:
    """Compute the pre-dispatch upper bound of a request (ADR-0014).

    Strict mode raises :class:`UnboundedRequestError` unless the result is VERIFIED. Non-strict
    mode returns PROVISIONAL or PARTIAL quotes, with explicit reasons, for the failure policy.
    Request parameters are only read, never modified. ``protocol`` names the provider whose
    API an OpenAI- or Anthropic-compatible ``provider`` reproduces (see ``measure_request``).
    """
    return quote_measurement(
        measure_request(provider, api, request, protocol=protocol),
        stack=stack,
        profiles=profiles,
        at=at,
        strict=strict,
    )


def quote_measurement(
    measurement: RequestMeasurement,
    *,
    stack: CatalogStack,
    profiles: ProfileRegistry,
    at: datetime,
    strict: bool,
) -> BoundQuote:
    envelope = compile_envelope(measurement, stack=stack, profiles=profiles, at=at)
    bound = bound_measurement(envelope, measurement)
    if strict and bound.quality is not BoundQuality.VERIFIED:
        raise UnboundedRequestError(bound.reasons)
    return BoundQuote(
        provider=measurement.provider,
        api=measurement.api,
        model_requested=measurement.model,
        model=envelope.canonical_model,
        at=at,
        input_tokens_bound=bound.input_tokens,
        output_tokens_bound=bound.output_tokens,
        exact=bound.exact,
        hold=NanoUSD(bound.hold_nano),
        quality=bound.quality,
        catalogs=envelope.catalogs,
        profiles=envelope.profiles,
        worst_case=bound.label,
        reasons=bound.reasons,
        measurement=measurement,
        envelope=envelope,
    )
