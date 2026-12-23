import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any, Final, NoReturn, TypeVar

from usagegate_core.money import NANOS_PER_USD, InvalidAmountError, format_decimal, parse_decimal
from usagegate_core.pricing.catalog import (
    CatalogLayer,
    Conditions,
    EffectiveBasis,
    EffectivePeriod,
    ModelEntry,
    Multiplier,
    PriceCatalog,
    PriceRule,
    Provenance,
    SourceRef,
    Tier,
    VerificationStatus,
)
from usagegate_core.pricing.errors import (
    CatalogValidationError,
    InvalidCatalogEntryError,
    SnapshotFormatError,
)

FORMAT: Final = "usagegate.price-catalog/1"

Json = dict[str, Any]
_T = TypeVar("_T")


def catalog_fingerprint(catalog: PriceCatalog) -> str:
    return _fingerprint(encode_catalog(catalog))


def encode_catalog(catalog: PriceCatalog) -> Json:
    """Canonical JSON-ready representation (without fingerprint)."""
    return {
        "format": FORMAT,
        "catalog_id": catalog.catalog_id,
        "version": catalog.version,
        "layer": catalog.layer.value,
        "organization_id": catalog.organization_id,
        "currency": catalog.currency,
        "published_at": _time(catalog.published_at),
        "sources": [_source(s) for s in sorted(catalog.sources, key=lambda s: s.source_id)],
        "models": [
            {
                "provider": m.provider,
                "model": m.model,
                "aliases": sorted(m.aliases),
                "prefixes": list(m.prefixes),
                "patterns": list(m.patterns),
                "context_window": m.context_window,
            }
            for m in sorted(catalog.models, key=lambda m: (m.provider, m.model))
        ],
        "rules": [_rule(r) for r in sorted(catalog.rules, key=lambda r: r.rule_id)],
        "multipliers": [
            _multiplier(m) for m in sorted(catalog.multipliers, key=lambda m: m.multiplier_id)
        ],
    }


def dumps_catalog(catalog: PriceCatalog, *, compact: bool = False) -> str:
    """Snapshot text including its fingerprint (indented, or compact for shipped artifacts).

    The fingerprint is computed over the canonical encoding, so it is identical either way.
    """
    payload = encode_catalog(catalog)
    payload["fingerprint"] = _fingerprint(payload)
    if compact:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def loads_catalog(text: str | bytes) -> PriceCatalog:
    """Parse and fully validate a snapshot. Raises :class:`SnapshotFormatError` on any defect."""
    try:
        raw = json.loads(
            text,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except json.JSONDecodeError as error:
        raise SnapshotFormatError("$", f"invalid JSON: {error}") from error
    reader = _Reader("$", raw)
    fingerprint = reader.optional_str("fingerprint")
    catalog = _decode_catalog(reader)
    if fingerprint is not None and fingerprint != catalog_fingerprint(catalog):
        raise SnapshotFormatError("$.fingerprint", "does not match the snapshot content")
    return catalog


# ----------------------------------------------------------------------------- encoding


def _fingerprint(payload: Json) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _time(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _usd(nano_per_block: Fraction) -> str:
    return format_decimal(
        Fraction(nano_per_block.numerator, nano_per_block.denominator * NANOS_PER_USD)
    )


def _period(period: EffectivePeriod) -> Json:
    return {"start": _time(period.start), "end": _time(period.end) if period.end else None}


def _when(when: Conditions) -> Json:
    return dict(sorted(when))


def _source(source: SourceRef) -> Json:
    return {
        "source_id": source.source_id,
        "name": source.name,
        "uri": source.uri,
        "revision": source.revision,
        "license": source.license,
        "retrieved_at": _time(source.retrieved_at),
        "upstream_published_at": (
            _time(source.upstream_published_at) if source.upstream_published_at else None
        ),
    }


def _provenance(provenance: Provenance) -> Json:
    return {
        "source_id": provenance.source_id,
        "verification": provenance.verification.value,
        "effective_basis": provenance.effective_basis.value,
        "verified_against": provenance.verified_against,
        "verified_at": _time(provenance.verified_at) if provenance.verified_at else None,
        "note": provenance.note,
    }


def _rule(rule: PriceRule) -> Json:
    return {
        "rule_id": rule.rule_id,
        "provider": rule.provider,
        "model": rule.model,
        "dimension": rule.dimension,
        "when": _when(rule.when),
        "unit_block": rule.unit_block,
        "usd_per_block": _usd(rule.nano_per_block),
        "tiers": [{"above": t.above, "usd_per_block": _usd(t.nano_per_block)} for t in rule.tiers],
        "tier_basis": list(rule.tier_basis),
        "effective": _period(rule.effective),
        "provenance": _provenance(rule.provenance),
    }


def _multiplier(multiplier: Multiplier) -> Json:
    return {
        "multiplier_id": multiplier.multiplier_id,
        "name": multiplier.name,
        "provider": multiplier.provider,
        "model": multiplier.model,
        "when": _when(multiplier.when),
        "factor": format_decimal(multiplier.factor),
        "applies_to": list(multiplier.applies_to),
        "effective": _period(multiplier.effective),
        "provenance": _provenance(multiplier.provenance),
    }


# ----------------------------------------------------------------------------- decoding


def _reject_float(text: str) -> NoReturn:
    raise SnapshotFormatError("$", f"JSON number {text} is not allowed; use a decimal string")


def _reject_constant(text: str) -> NoReturn:
    raise SnapshotFormatError("$", f"JSON constant {text} is not allowed")


def _reject_duplicate_keys(pairs: Sequence[tuple[str, Any]]) -> Json:
    result: Json = {}
    for key, value in pairs:
        if key in result:
            raise SnapshotFormatError("$", f"duplicate key {key!r}")
        result[key] = value
    return result


class _Reader:
    """Typed, path-aware access to one JSON object; tracks keys to reject unknown ones."""

    def __init__(self, path: str, value: object) -> None:
        if not isinstance(value, dict):
            raise SnapshotFormatError(path, "expected an object")
        self.path = path
        self._data: Mapping[str, object] = value
        self._seen: set[str] = set()

    def _get(self, key: str) -> object:
        self._seen.add(key)
        if key not in self._data:
            raise SnapshotFormatError(f"{self.path}.{key}", "is required")
        return self._data[key]

    def _fail(self, key: str, message: str) -> NoReturn:
        raise SnapshotFormatError(f"{self.path}.{key}", message)

    def text(self, key: str) -> str:
        value = self._get(key)
        if not isinstance(value, str):
            self._fail(key, "expected a string")
        return value

    def optional_str(self, key: str) -> str | None:
        self._seen.add(key)
        value = self._data.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            self._fail(key, "expected a string or null")
        return value

    def integer(self, key: str) -> int:
        value = self._get(key)
        if type(value) is not int:
            self._fail(key, "expected an integer")
        return value

    def optional_int(self, key: str) -> int | None:
        self._seen.add(key)
        value = self._data.get(key)
        if value is None:
            return None
        if type(value) is not int:
            self._fail(key, "expected an integer or null")
        return value

    def decimal(self, key: str) -> Fraction:
        text = self.text(key)
        try:
            return parse_decimal(text)
        except InvalidAmountError as error:
            self._fail(key, str(error))

    def time(self, key: str) -> datetime:
        return self._parse_time(key, self.text(key))

    def optional_time(self, key: str) -> datetime | None:
        text = self.optional_str(key)
        return None if text is None else self._parse_time(key, text)

    def _parse_time(self, key: str, text: str) -> datetime:
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            self._fail(key, f"invalid ISO 8601 timestamp {text!r}")
        if moment.utcoffset() is None:
            self._fail(key, "timestamp must include a UTC offset")
        return moment

    def texts(self, key: str) -> list[str]:
        values = self._get(key)
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            self._fail(key, "expected an array of strings")
        return values

    def objects(self, key: str) -> "list[_Reader]":
        values = self._get(key)
        if not isinstance(values, list):
            self._fail(key, "expected an array")
        return [_Reader(f"{self.path}.{key}[{i}]", v) for i, v in enumerate(values)]

    def child(self, key: str) -> "_Reader":
        return _Reader(f"{self.path}.{key}", self._get(key))

    def string_map(self, key: str) -> dict[str, str]:
        value = self._get(key)
        if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
            self._fail(key, "expected an object of string values")
        return dict(value)

    def finish(self) -> None:
        unknown = sorted(set(self._data) - self._seen)
        if unknown:
            raise SnapshotFormatError(self.path, f"unknown keys {unknown}")


def _build(path: str, factory: Callable[[], _T]) -> _T:
    try:
        return factory()
    except InvalidCatalogEntryError as error:
        raise SnapshotFormatError(path, str(error)) from error


def _decode_catalog(reader: _Reader) -> PriceCatalog:
    if reader.text("format") != FORMAT:
        raise SnapshotFormatError("$.format", f"expected {FORMAT!r}")
    catalog_id = reader.text("catalog_id")
    version = reader.text("version")
    layer = reader.text("layer")
    organization_id = reader.optional_str("organization_id")
    currency = reader.text("currency")
    published_at = reader.time("published_at")
    sources = [_decode_source(r) for r in reader.objects("sources")]
    models = [_decode_model(r) for r in reader.objects("models")]
    rules = [_decode_rule(r) for r in reader.objects("rules")]
    multipliers = [_decode_multiplier(r) for r in reader.objects("multipliers")]
    reader.finish()
    if layer not in {member.value for member in CatalogLayer}:
        raise SnapshotFormatError("$.layer", f"unknown layer {layer!r}")
    try:
        return PriceCatalog(
            catalog_id=catalog_id,
            version=version,
            layer=CatalogLayer(layer),
            organization_id=organization_id,
            currency=currency,
            published_at=published_at,
            sources=tuple(sources),
            models=tuple(models),
            rules=tuple(rules),
            multipliers=tuple(multipliers),
        )
    except InvalidCatalogEntryError as error:
        raise SnapshotFormatError("$", str(error)) from error
    except CatalogValidationError as error:
        raise SnapshotFormatError("$", str(error)) from error


def _decode_source(r: _Reader) -> SourceRef:
    source = _build(
        r.path,
        lambda: SourceRef(
            source_id=r.text("source_id"),
            name=r.text("name"),
            uri=r.text("uri"),
            revision=r.text("revision"),
            license=r.text("license"),
            retrieved_at=r.time("retrieved_at"),
            upstream_published_at=r.optional_time("upstream_published_at"),
        ),
    )
    r.finish()
    return source


def _decode_model(r: _Reader) -> ModelEntry:
    aliases = r.texts("aliases")
    if len(set(aliases)) != len(aliases):
        raise SnapshotFormatError(f"{r.path}.aliases", "contains duplicates")
    entry = _build(
        r.path,
        lambda: ModelEntry(
            provider=r.text("provider"),
            model=r.text("model"),
            aliases=frozenset(aliases),
            prefixes=tuple(r.texts("prefixes")),
            patterns=tuple(r.texts("patterns")),
            context_window=r.optional_int("context_window"),
        ),
    )
    r.finish()
    return entry


def _decode_provenance(r: _Reader) -> Provenance:
    verification = _enum(r, "verification", VerificationStatus)
    basis = _enum(r, "effective_basis", EffectiveBasis)
    provenance = _build(
        r.path,
        lambda: Provenance(
            source_id=r.text("source_id"),
            verification=verification,
            effective_basis=basis,
            verified_against=r.optional_str("verified_against"),
            verified_at=r.optional_time("verified_at"),
            note=r.text("note"),
        ),
    )
    r.finish()
    return provenance


_E = TypeVar("_E", VerificationStatus, EffectiveBasis)


def _enum(r: _Reader, key: str, enum: type[_E]) -> _E:
    value = r.text(key)
    try:
        return enum(value)
    except ValueError:
        raise SnapshotFormatError(f"{r.path}.{key}", f"unknown value {value!r}") from None


def _decode_period(r: _Reader) -> EffectivePeriod:
    period = _build(r.path, lambda: EffectivePeriod(r.time("start"), r.optional_time("end")))
    r.finish()
    return period


def _usd_to_nano(r: _Reader, key: str) -> Fraction:
    return r.decimal(key) * NANOS_PER_USD


def _decode_tier(r: _Reader) -> Tier:
    tier = _build(r.path, lambda: Tier(r.integer("above"), _usd_to_nano(r, "usd_per_block")))
    r.finish()
    return tier


def _decode_rule(r: _Reader) -> PriceRule:
    when = r.string_map("when")
    rule = _build(
        r.path,
        lambda: PriceRule(
            rule_id=r.text("rule_id"),
            provider=r.text("provider"),
            model=r.text("model"),
            dimension=r.text("dimension"),
            when=frozenset(when.items()),
            unit_block=r.integer("unit_block"),
            nano_per_block=_usd_to_nano(r, "usd_per_block"),
            tiers=tuple(_decode_tier(t) for t in r.objects("tiers")),
            tier_basis=tuple(r.texts("tier_basis")),
            effective=_decode_period(r.child("effective")),
            provenance=_decode_provenance(r.child("provenance")),
        ),
    )
    r.finish()
    return rule


def _decode_multiplier(r: _Reader) -> Multiplier:
    when = r.string_map("when")
    multiplier = _build(
        r.path,
        lambda: Multiplier(
            multiplier_id=r.text("multiplier_id"),
            name=r.text("name"),
            provider=r.text("provider"),
            model=r.optional_str("model"),
            when=frozenset(when.items()),
            factor=r.decimal("factor"),
            applies_to=tuple(r.texts("applies_to")),
            effective=_decode_period(r.child("effective")),
            provenance=_decode_provenance(r.child("provenance")),
        ),
    )
    r.finish()
    return multiplier
