from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from usagegate.errors import UnboundedRequest
from usagegate_core.admission import MAX_BOUND_NANO, BoundQuality
from usagegate_core.bounds import (
    BoundQuote,
    ProfileRegistry,
    RequestShapeError,
    UnboundedRequestError,
    measure_request,
    quote_measurement,
)
from usagegate_core.measurement import MeasurementError, RequestMeasurement
from usagegate_core.pricing.engine import CatalogStack


@dataclass(frozen=True, slots=True, kw_only=True)
class Bound:
    """The maximum billable cost of one attempt: what admission reserves before dispatch.

    Build it with ``client.quote`` (an estimate with the prices of this package; admission
    computes the amount again with the prices of the server) or :meth:`Bound.manual` (an amount
    you vouch for; never VERIFIED, so strict budgets reject it at admission).
    """

    provider: str
    api: str
    model: str
    hold_nano: int
    quality: BoundQuality
    reasons: tuple[str, ...] = ()
    requested: Mapping[str, str] = field(default_factory=dict)
    """Price-relevant request parameters, recorded with the usage for pricing (ADR-0017)."""
    quote: BoundQuote | None = None
    measured: "MeasuredCall | None" = None
    """What the server computes the bound from. Without it, ``hold_nano`` is reserved."""

    def __post_init__(self) -> None:
        if type(self.hold_nano) is not int or not 1 <= self.hold_nano <= MAX_BOUND_NANO:
            raise ValueError(f"hold_nano must be an int in [1, {MAX_BOUND_NANO}]")

    @classmethod
    def manual(
        cls, *, nano: int, provider: str, api: str, model: str, reason: str = "manual bound"
    ) -> "Bound":
        """A caller-supplied bound (PROVISIONAL): for endpoints the catalog cannot price."""
        return cls(
            provider=provider,
            api=api,
            model=model,
            hold_nano=nano,
            quality=BoundQuality.PROVISIONAL,
            reasons=(reason,),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class MeasuredCall:
    """What admission may see of a request: its sizes and price-relevant parameters.

    There is one measurement per provider request, and several only for a provider batch.
    """

    measurements: tuple[RequestMeasurement, ...]
    strict: bool
    """Refuse the call unless every billable dimension has a VERIFIED bound."""

    @property
    def provider(self) -> str:
        return self.measurements[0].provider

    @property
    def api(self) -> str:
        return self.measurements[0].api

    @property
    def model(self) -> str:
        return self.measurements[0].model

    @property
    def requested(self) -> Mapping[str, str]:
        return dict(self.measurements[0].requested)


def measure(
    provider: str,
    api: str,
    request: Mapping[str, object],
    *,
    strict: bool,
    protocol: str | None = None,
) -> MeasuredCall:
    """Measure a request without pricing it. Pure and local."""
    try:
        measurement = measure_request(provider, api, request, protocol=protocol)
    except (RequestShapeError, MeasurementError) as error:
        raise UnboundedRequest((str(error),)) from error
    return MeasuredCall(measurements=(measurement,), strict=strict)


def quote(
    provider: str,
    api: str,
    request: Mapping[str, object],
    *,
    stack: CatalogStack,
    profiles: ProfileRegistry,
    strict: bool,
    protocol: str | None = None,
    at: datetime | None = None,
) -> Bound:
    """Bound a request with the given catalogs. Pure: never performs I/O.

    Raises :class:`UnboundedRequest` when the request cannot be priced at all, or, with
    ``strict=True``, when any billable dimension lacks VERIFIED coverage (ADR-0014).
    """
    call = measure(provider, api, request, strict=strict, protocol=protocol)
    try:
        result = quote_measurement(
            call.measurements[0],
            stack=stack,
            profiles=profiles,
            at=at or datetime.now(UTC),
            strict=strict,
        )
    except UnboundedRequestError as error:
        raise UnboundedRequest(error.reasons) from error
    if result.hold.nanos < 1:
        raise UnboundedRequest(("bound is zero: the catalog prices this request at nothing",))
    if result.hold.nanos > MAX_BOUND_NANO:
        raise UnboundedRequest((f"bound {result.hold} exceeds the admissible maximum",))
    return Bound(
        provider=provider,
        api=api,
        model=result.model_requested,
        hold_nano=result.hold.nanos,
        quality=BoundQuality(result.quality.value),
        reasons=result.reasons,
        requested=dict(call.requested),
        quote=result,
    )
