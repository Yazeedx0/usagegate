import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from itertools import product
from math import lcm
from typing import Any, Final

from usagegate_core.admission import BoundQuality
from usagegate_core.bounds.profiles import Aspect, ProfileRegistry, ProfileStatus
from usagegate_core.measurement import FEATURE_REASONS, RequestMeasurement
from usagegate_core.money import ExactNano, round_hold
from usagegate_core.pricing.catalog import (
    Conditions,
    PriceRule,
    VerificationStatus,
    dimension_in_scope,
    require_aware,
)
from usagegate_core.pricing.engine import BillableUsage, CatalogRef, CatalogStack, PricingContext
from usagegate_core.pricing.errors import MissingPriceError, PricingError

# A cost envelope is the upper-bound price of one class of requests: the same provider, API,
# model and price-relevant parameters, whatever their size. The catalog, its tiers and
# multipliers, every tier the provider may execute the request in and the bound profiles are
# resolved once, by the pricing engine, into a few integer rates. Bounding a request is then
# integer arithmetic on its measured sizes:
#
#   input  = text_bytes + token_ids + framing          output = output cap x choices
#   cost   = max over tiers and rates (input rate x input + output rate x output) / scale
#   bound  = cost rounded up to nano-USD
#
# The server bounds admissions this way, and gives envelopes to SDKs that admit from client
# leases while it is unreachable. An envelope never changes; it is identified by its content.

ENVELOPE_VERSION: Final = 1
_VERIFIED_PRICES: Final = frozenset(
    {VerificationStatus.PROVIDER_VERIFIED, VerificationStatus.ORGANIZATION_OVERRIDE}
)
_ORDER: Final = (BoundQuality.VERIFIED, BoundQuality.PROVISIONAL, BoundQuality.PARTIAL)
NO_CAP: Final = "request sets no output-token cap: only the context window bounds it"
NO_WINDOW: Final = "no context window known: output is unbounded"


class UnboundedRequestError(Exception):
    """No acceptable upper bound exists for this request under the requested enforcement mode."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = reasons
        super().__init__("request cannot be bounded: " + "; ".join(reasons))


def worst(qualities: Iterable[BoundQuality]) -> BoundQuality:
    return max(qualities, key=_ORDER.index)


@dataclass(frozen=True, slots=True)
class Rate:
    """Prices per token in units of nano-USD / ``scale`` that can apply together."""

    input: int
    output: int
    label: str
    """Which execution and token classes this is: explains a bound, does not affect it."""


@dataclass(frozen=True, slots=True)
class Segment:
    """Rates for input counts above ``above``, up to the next segment."""

    above: int
    rates: tuple[Rate, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class CostEnvelope:
    provider: str
    api: str
    model: str
    """As requested; ``canonical_model`` is the catalog's name for it."""
    canonical_model: str
    protocol: str
    requested: Conditions
    cache_writes: tuple[str, ...]
    reasoning_disabled: bool
    request_tokens: int
    message_tokens: int
    tool_tokens: int
    default_output_cap: int | None
    """Used when a request sets no cap: the context window, if the catalog knows it."""
    bills_output: bool
    scale: int
    segments: tuple[Segment, ...]
    quality: BoundQuality
    """The best quality a request of this class can have."""
    reasons: tuple[str, ...]
    """Why ``quality`` is not VERIFIED (empty when it is)."""
    catalogs: tuple[CatalogRef, ...]
    profiles: tuple[str, ...]
    valid_from: datetime
    valid_until: datetime | None
    """When a price or a verification it rests on changes. Not usable outside this interval."""
    envelope_id: str = field(init=False)

    def __post_init__(self) -> None:
        encoded = json.dumps(self._content(), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        object.__setattr__(self, "envelope_id", f"sha256:{digest}")

    def covers(self, measurement: RequestMeasurement, at: datetime) -> bool:
        return (
            envelope_class(measurement) == envelope_class(self)
            and self.valid_from <= at
            and (self.valid_until is None or at < self.valid_until)
        )

    def _content(self) -> dict[str, Any]:
        return {
            "v": ENVELOPE_VERSION,
            "provider": self.provider,
            "api": self.api,
            "model": self.model,
            "canonical_model": self.canonical_model,
            "protocol": self.protocol,
            "requested": dict(sorted(self.requested)),
            "cache_writes": list(self.cache_writes),
            "reasoning_disabled": self.reasoning_disabled,
            "request_tokens": self.request_tokens,
            "message_tokens": self.message_tokens,
            "tool_tokens": self.tool_tokens,
            "default_output_cap": self.default_output_cap,
            "bills_output": self.bills_output,
            "scale": self.scale,
            "segments": [
                {
                    "above": s.above,
                    "rates": [
                        {"input": r.input, "output": r.output, "label": r.label} for r in s.rates
                    ],
                }
                for s in self.segments
            ],
            "quality": self.quality.value,
            "reasons": list(self.reasons),
            "catalogs": [
                {"catalog_id": c.catalog_id, "version": c.version, "fingerprint": c.fingerprint}
                for c in self.catalogs
            ],
            "profiles": list(self.profiles),
            "valid_from": self.valid_from.isoformat(),
            "valid_until": None if self.valid_until is None else self.valid_until.isoformat(),
        }

    def to_json_dict(self) -> dict[str, Any]:
        return {"envelope_id": self.envelope_id, **self._content()}

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> "CostEnvelope":
        """Raises ``ValueError`` for another version, or content that does not match its id."""
        if data.get("v") != ENVELOPE_VERSION:
            raise ValueError(f"unsupported cost envelope version {data.get('v')!r}")
        until = data["valid_until"]
        envelope = cls(
            provider=data["provider"],
            api=data["api"],
            model=data["model"],
            canonical_model=data["canonical_model"],
            protocol=data["protocol"],
            requested=frozenset(data["requested"].items()),
            cache_writes=tuple(data["cache_writes"]),
            reasoning_disabled=data["reasoning_disabled"],
            request_tokens=data["request_tokens"],
            message_tokens=data["message_tokens"],
            tool_tokens=data["tool_tokens"],
            default_output_cap=data["default_output_cap"],
            bills_output=data["bills_output"],
            scale=data["scale"],
            segments=tuple(
                Segment(
                    s["above"], tuple(Rate(r["input"], r["output"], r["label"]) for r in s["rates"])
                )
                for s in data["segments"]
            ),
            quality=BoundQuality(data["quality"]),
            reasons=tuple(data["reasons"]),
            catalogs=tuple(
                CatalogRef(c["catalog_id"], c["version"], c["fingerprint"])
                for c in data["catalogs"]
            ),
            profiles=tuple(data["profiles"]),
            valid_from=datetime.fromisoformat(data["valid_from"]),
            valid_until=None if until is None else datetime.fromisoformat(until),
        )
        if envelope.envelope_id != data["envelope_id"]:
            raise ValueError("the cost envelope does not match its id")
        return envelope


EnvelopeClass = tuple[str, str, str, str, Conditions, tuple[str, ...], bool]


def envelope_class(source: RequestMeasurement | CostEnvelope) -> EnvelopeClass:
    """What two requests must share to have the same envelope."""
    return (
        source.provider,
        source.api,
        source.protocol,
        source.model,
        source.requested,
        source.cache_writes,
        source.reasoning_disabled,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class EnvelopeBound:
    """The bound of one measured request."""

    input_tokens: int
    output_tokens: int
    exact: ExactNano
    hold_nano: int
    quality: BoundQuality
    reasons: tuple[str, ...]
    label: str
    """The combination that costs the most."""


def bound_measurement(envelope: CostEnvelope, measurement: RequestMeasurement) -> EnvelopeBound:
    """Upper bound of one attempt: integer arithmetic only, no catalog access."""
    if envelope_class(measurement) != envelope_class(envelope):
        raise ValueError("the cost envelope is for another class of requests")
    qualities, reasons = [envelope.quality], [FEATURE_REASONS[f] for f in measurement.unsupported]
    if reasons:
        qualities.append(BoundQuality.PARTIAL)
    reasons += envelope.reasons
    tokens = (
        measurement.text_bytes
        + measurement.token_ids
        + envelope.request_tokens
        + envelope.message_tokens * measurement.messages
        + envelope.tool_tokens * measurement.tools
    )
    output = 0
    if envelope.bills_output:
        cap = measurement.output_cap
        if cap is None:
            qualities.append(BoundQuality.PROVISIONAL)
            reasons.append(NO_CAP)
            cap = envelope.default_output_cap
            if cap is None:
                qualities.append(BoundQuality.PARTIAL)
                reasons.append(NO_WINDOW)
                cap = 0
        output = cap * measurement.choices
    # A higher tier can be cheaper, so the largest count of every tier below is a candidate too.
    highest, label = -1, ""
    for segment, following in zip(
        envelope.segments, (*(s.above for s in envelope.segments[1:]), None), strict=True
    ):
        if segment.above and segment.above >= tokens:
            break
        count = tokens if following is None else min(tokens, following)
        for rate in segment.rates:
            cost = rate.input * count + rate.output * output
            if cost > highest:
                highest, label = cost, rate.label
    exact = ExactNano(Fraction(highest, envelope.scale))
    return EnvelopeBound(
        input_tokens=tokens,
        output_tokens=output,
        exact=exact,
        hold_nano=round_hold(exact).nanos,
        quality=worst(qualities),
        reasons=tuple(reasons),
        label=label,
    )


# ---------------------------------------------------------------------------------- compilation
@dataclass
class _Evidence:
    """Accumulates why an envelope is not VERIFIED, and which evidence it rests on."""

    at: datetime
    reasons: list[str] = field(default_factory=list)
    used: list[str] = field(default_factory=list)
    changes: list[datetime] = field(default_factory=list)
    partial: bool = False

    def uncovered(self, reason: str) -> None:
        self.partial = True
        self.reasons.append(reason)

    @property
    def quality(self) -> BoundQuality:
        if self.partial:
            return BoundQuality.PARTIAL
        return BoundQuality.PROVISIONAL if self.reasons else BoundQuality.VERIFIED


def compile_envelope(
    measurement: RequestMeasurement,
    *,
    stack: CatalogStack,
    profiles: ProfileRegistry,
    at: datetime,
) -> CostEnvelope:
    """Resolve prices and bound evidence for the class of ``measurement`` (ADR-0014).

    The sizes in ``measurement`` are not used. Raises :class:`UnboundedRequestError` if the
    model or every way of executing the request is unpriced.
    """
    evidence = _Evidence(require_aware("at", at))
    provider = measurement.provider
    try:
        model = stack.resolve_model(provider, measurement.model)
    except PricingError as error:
        raise UnboundedRequestError((f"model cannot be priced: {error}",)) from error

    def lookup(aspect: Aspect) -> tuple[int, int, int, bool | None]:
        return _profile(profiles, measurement, model, aspect, evidence)

    framing = lookup(Aspect.TEXT_INPUT)
    bills_output = bool(measurement.output_dimensions)
    if bills_output:
        *_, includes_reasoning = lookup(Aspect.OUTPUT_CAP)
        if includes_reasoning is False and not measurement.reasoning_disabled:
            evidence.uncovered("reasoning tokens are not bounded by the output cap")
    if measurement.input_dimensions != ("input.text",):
        lookup(Aspect.CACHE_PRICING)

    segments, scale = _rates(measurement, stack, model, evidence)
    began, ends = _validity(stack, provider, model, evidence)
    return CostEnvelope(
        provider=provider,
        api=measurement.api,
        model=measurement.model,
        canonical_model=model,
        protocol=measurement.protocol,
        requested=measurement.requested,
        cache_writes=measurement.cache_writes,
        reasoning_disabled=measurement.reasoning_disabled,
        request_tokens=framing[0],
        message_tokens=framing[1],
        tool_tokens=framing[2],
        default_output_cap=_context_window(stack, provider, model) if bills_output else None,
        bills_output=bills_output,
        scale=scale,
        segments=segments,
        quality=evidence.quality,
        reasons=tuple(evidence.reasons),
        catalogs=stack.refs,
        profiles=tuple(evidence.used),
        valid_from=began,
        valid_until=ends,
    )


def _profile(
    registry: ProfileRegistry,
    measurement: RequestMeasurement,
    model: str,
    aspect: Aspect,
    evidence: _Evidence,
) -> tuple[int, int, int, bool | None]:
    """Framing tokens per request, message and tool, and whether the cap bounds reasoning."""
    profile = registry.lookup(
        measurement.provider, measurement.api, model, aspect, protocol=measurement.protocol
    )
    if profile is None:
        evidence.uncovered(f"no bound profile for {aspect.value}")
        return 0, 0, 0, None
    evidence.used.append(profile.profile_id)
    status = profile.effective_status(evidence.at)
    if status is ProfileStatus.VERIFIED:
        if profile.expires_at is not None:
            evidence.changes.append(profile.expires_at)
    else:
        expired = profile.status is ProfileStatus.VERIFIED
        evidence.reasons.append(
            f"profile {profile.profile_id} is {'expired' if expired else 'provisional'}"
        )
    return (
        profile.per_request_tokens,
        profile.per_message_tokens,
        profile.per_tool_tokens,
        profile.cap_includes_reasoning is True,
    )


def _context_window(stack: CatalogStack, provider: str, model: str) -> int | None:
    for catalog in stack.layers:
        for entry in catalog.models:
            if entry.provider == provider and entry.model == model and entry.context_window:
                return entry.context_window
    return None


def _tier_prices(
    rule: PriceRule, above: int, inputs: tuple[str, ...], outputs: tuple[str, ...]
) -> list[Fraction]:
    """Block prices that can apply when the input count is just over ``above``."""
    counts_input = all(dimension_in_scope(name, rule.tier_basis) for name in inputs)
    counts_output = any(dimension_in_scope(name, rule.tier_basis) for name in outputs)
    if not rule.tiers or (counts_input and not counts_output):
        return [rule.price_for_basis(above + 1)[0]]
    # The tier depends on output tokens or on how the input divides into price classes, which is
    # not known before the call: any of its prices can apply.
    return [rule.nano_per_block, *(tier.nano_per_block for tier in rule.tiers)]


def _rates(
    measurement: RequestMeasurement, stack: CatalogStack, model: str, evidence: _Evidence
) -> tuple[tuple[Segment, ...], int]:
    """The rates of every way in which the provider may execute and count the request.

    Every executed outcome the request can lead to (tier, speed, region, ...) is priced as if the
    provider had reported it. Undocumented outcomes are coverage gaps (PARTIAL).
    """
    provider = measurement.provider
    inputs, outputs = measurement.input_dimensions, measurement.output_dimensions
    options, gaps = stack.attributes.outcome_options(provider, model, measurement.requested)
    for gap in gaps:
        evidence.uncovered(f"undocumented execution outcomes for {gap}")
    rules = {
        (catalog.catalog_id, rule.rule_id): rule
        for catalog in stack.layers
        for rule in catalog.rules
        if rule.provider == provider and rule.model == model
    }
    limits = sorted({0, *(tier.above for rule in rules.values() for tier in rule.tiers)})
    unpriced: set[str] = set()
    statuses: set[VerificationStatus] = set()
    found: list[list[tuple[Fraction, Fraction, str]]] = [[] for _ in limits]
    for attributes in options:
        context = PricingContext(provider, measurement.model, evidence.at, attributes)
        # Per dimension and tier limit: the prices per token that can apply.
        prices: dict[str, list[list[Fraction]]] = {"": [[Fraction(0)] for _ in limits]}
        for dimension in (*inputs, *outputs):
            try:
                (line,) = stack.price(BillableUsage.of({dimension: 1}), context).lines
            except MissingPriceError as error:
                unpriced.update(
                    f"{u.dimension or 'all dimensions'} under {_render(attributes)} "
                    f"({u.reason.value})"
                    for u in error.unresolved
                )
                continue
            statuses |= line.verifications
            rule = rules[line.catalog_id, line.rule_id]
            prices[dimension] = [
                [
                    price * line.factor * Fraction(1, rule.unit_block)
                    for price in _tier_prices(rule, above, inputs, outputs)
                ]
                for above in limits
            ]
        for d_in, d_out in product(inputs, outputs or ("",)):
            if d_in in prices and d_out in prices:
                label = _render(attributes, d_in, d_out)
                for rates, ins, outs in zip(found, prices[d_in], prices[d_out], strict=True):
                    rates += [(i, o, label) for i, o in product(ins, outs)]
    for item in sorted(unpriced):
        evidence.uncovered(f"no price for {item}")
    if not all(found):
        raise UnboundedRequestError(tuple(evidence.reasons) or ("no priced allocation",))
    if statuses - _VERIFIED_PRICES:
        evidence.reasons.append("prices are not provider-verified")
    scale = lcm(*(part.denominator for rates in found for i, o, _ in rates for part in (i, o)))
    segments: list[Segment] = []
    for above, rates in zip(limits, found, strict=True):
        segment = Segment(above, _highest(rates, scale))
        if not segments or _numbers(segments[-1]) != _numbers(segment):
            segments.append(segment)
    return tuple(segments), scale


def _numbers(segment: Segment) -> list[tuple[int, int]]:
    return [(rate.input, rate.output) for rate in segment.rates]


def _highest(rates: list[tuple[Fraction, Fraction, str]], scale: int) -> tuple[Rate, ...]:
    """Without the rates that another one exceeds for every count."""
    kept: list[Rate] = []
    ordered = sorted(rates, key=lambda r: (-r[0], -r[1], r[2]))
    for i, o, label in ordered:
        if not kept or o * scale > kept[-1].output:
            kept.append(Rate(int(i * scale), int(o * scale), label))
    return tuple(kept)


def _validity(
    stack: CatalogStack, provider: str, model: str, evidence: _Evidence
) -> tuple[datetime, datetime | None]:
    """The interval around ``evidence.at`` in which no price of this model changes."""
    periods = [
        rule.effective
        for catalog in stack.layers
        for rule in catalog.rules
        if rule.provider == provider and rule.model == model
    ]
    periods += [
        multiplier.effective
        for catalog in stack.layers
        for multiplier in catalog.multipliers
        if multiplier.provider == provider and multiplier.model in (None, model)
    ]
    moments = {p.start for p in periods} | {p.end for p in periods if p.end is not None}
    before = [m for m in moments if m <= evidence.at]
    after = [m for m in (*moments, *evidence.changes) if m > evidence.at]
    return max(before, default=evidence.at), min(after, default=None)


def _render(attributes: Conditions, *dimensions: str) -> str:
    executed = ",".join(f"{k}={v}" for k, v in sorted(attributes))
    return " ".join(filter(None, ("{" + executed + "}", *dimensions)))
