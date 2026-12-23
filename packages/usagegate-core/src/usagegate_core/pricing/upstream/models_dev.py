import tomllib
from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction
from typing import Final

from usagegate_core.pricing.catalog import Conditions, SourceRef, conditions
from usagegate_core.pricing.upstream.reference import ReferenceBuilder, RefPrice, Resolver
from usagegate_core.pricing.upstream.report import ImportFormatError, ImportResult, IssueCode
from usagegate_core.pricing.upstream.values import exact_number

PROVIDERS: Final = {"openai": "openai", "anthropic": "anthropic", "google": "google"}
PER_MTOK: Final = 1_000_000
PER_KCALL: Final = 1_000
_PATH_PARTS: Final = 4  # providers/<provider>/models/<id>.toml

_TEXT_DIMS: Final = (
    "input.text",
    "input.cache_read.text",
    "input.cache_write.text",
    "output.text",
    "output.reasoning",
)


def _table(value: object, where: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ImportFormatError(f"{where} must be a table")
    return value


def _list(value: object, where: str) -> list[object]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ImportFormatError(f"{where} must be an array")
    return value


def _tiers(section: Mapping[str, object], key: str, where: str) -> tuple[tuple[int, Fraction], ...]:
    """models.dev context overrides (``when = {context = {gt = N}}``) as cliff tiers [A]."""
    tiers: list[tuple[int, Fraction]] = []
    for i, raw_override in enumerate(_list(section.get("overrides"), f"{where}.overrides")):
        override = _table(raw_override, f"{where}.overrides[{i}]")
        when = _table(override.get("when"), f"{where}.overrides[{i}].when")
        context = when.get("context")
        if set(when) != {"context"} or not isinstance(context, Mapping) or set(context) != {"gt"}:
            raise ImportFormatError(f"{where}.overrides[{i}]: only context.gt is supported")
        threshold = context["gt"]
        value = (
            override.get(key)
            if key == "price"
            else _table(override.get("cache") or {}, "cache").get(key)
        )
        if type(threshold) is not int or value is None:
            continue
        tiers.append((threshold, exact_number(value, f"{where}.overrides[{i}].{key}")))
    return tuple(sorted(tiers))


def _base_prices(cost: Mapping[str, object], model: str) -> list[RefPrice]:
    prices: list[RefPrice] = []
    text = _table(cost.get("text") or {}, f"{model}.cost.text")
    text_in = _table(text.get("input") or {}, f"{model}.cost.text.input")
    if text_in.get("price") is not None:
        prices.append(
            RefPrice(
                "input.text",
                exact_number(text_in["price"], "input"),
                PER_MTOK,
                frozenset(),
                _tiers(text_in, "price", "input"),
            )
        )
    cache = _table(text_in.get("cache") or {}, f"{model}.cost.text.input.cache")
    if cache.get("read") is not None:
        prices.append(
            RefPrice(
                "input.cache_read.text",
                exact_number(cache["read"], "cache.read"),
                PER_MTOK,
                frozenset(),
                _tiers(text_in, "read", "input"),
            )
        )
    write = cache.get("write")
    if isinstance(write, Mapping):
        if write.get("5m") is not None:
            five_minutes = exact_number(write["5m"], "cache.write.5m")
            prices.extend(
                RefPrice(dim, five_minutes, PER_MTOK)
                for dim in ("input.cache_write.text", "input.cache_write_5m.text")
            )
        if write.get("1h") is not None:
            prices.append(
                RefPrice(
                    "input.cache_write_1h.text",
                    exact_number(write["1h"], "cache.write.1h"),
                    PER_MTOK,
                )
            )
    elif write is not None:
        prices.append(
            RefPrice("input.cache_write.text", exact_number(write, "cache.write"), PER_MTOK)
        )
    text_out = _table(text.get("output") or {}, f"{model}.cost.text.output")
    if text_out.get("price") is not None:
        out = exact_number(text_out["price"], "output")
        tiers = _tiers(text_out, "price", "output")
        reasoning = text_out.get("reasoning")
        prices.append(RefPrice("output.text", out, PER_MTOK, frozenset(), tiers))
        prices.append(
            RefPrice(
                "output.reasoning",
                exact_number(reasoning, "reasoning") if reasoning is not None else out,
                PER_MTOK,
                frozenset(),
                tiers,
            )
        )
    for modality in ("audio", "image"):
        section = _table(cost.get(modality) or {}, f"{model}.cost.{modality}")
        for direction in ("input", "output"):
            sub = _table(section.get(direction) or {}, f"{model}.cost.{modality}.{direction}")
            if sub.get("price") is not None and not sub.get("unit"):
                prices.append(
                    RefPrice(
                        f"{direction}.{modality}", exact_number(sub["price"], modality), PER_MTOK
                    )
                )
    search = _table(cost.get("web_search") or {}, f"{model}.cost.web_search")
    if search.get("price") is not None:
        prices.append(
            RefPrice(
                "tool.web_search.calls", exact_number(search["price"], "web_search"), PER_KCALL
            )
        )
    return prices


def _variant(when: Mapping[str, object]) -> Conditions | None:
    if len(when) != 1:
        return None
    ((key, test),) = when.items()
    if not isinstance(test, Mapping) or set(test) != {"equals"}:
        return None
    value = test["equals"]
    if key == "batch" and value is True:
        return conditions({"processing": "batch"})
    if key == "service_tier" and isinstance(value, str):
        return conditions({"service_tier": value})
    return None


def _model_prices(
    builder: ReferenceBuilder, provider: str, model: str, data: Mapping[str, object]
) -> list[RefPrice]:
    cost = _table(data.get("cost") or {}, f"{model}.cost")
    base = _base_prices(cost, model)
    prices = list(base)
    for i, raw in enumerate(_list(cost.get("multipliers"), f"{model}.cost.multipliers")):
        multiplier = _table(raw, f"{model}.cost.multipliers[{i}]")
        when = _variant(_table(multiplier.get("when") or {}, "when"))
        factor = _table(multiplier.get("factor") or {}, "factor")
        simple = factor.get("text")
        if when is None or set(factor) != {"text"} or isinstance(simple, Mapping) or simple is None:
            builder.issue(
                IssueCode.UNSUPPORTED_CONSTRAINT,
                provider,
                model,
                f"multiplier {dict(multiplier)!r}",
            )
            continue
        scale = exact_number(simple, "factor.text")
        prices += [
            RefPrice(
                p.dimension,
                p.usd_per_block * scale,
                p.unit_block,
                when,
                tuple((a, v * scale) for a, v in p.tiers),
            )
            for p in base
            if p.dimension in _TEXT_DIMS
        ]
    return prices


def import_models_dev(
    files: Mapping[str, str], *, source: SourceRef, resolve: Resolver
) -> ImportResult:
    """Reference catalog from models.dev ``providers/<p>/models/<id>.toml`` (comparison only)."""
    builder = ReferenceBuilder(source, resolve)
    for path in sorted(files):
        parts = path.split("/")
        if (
            len(parts) != _PATH_PARTS
            or parts[0] != "providers"
            or parts[2] != "models"
            or not parts[3].endswith(".toml")
        ):
            raise ImportFormatError(f"unexpected models.dev path {path!r}")
        provider = PROVIDERS.get(parts[1])
        if provider is None:
            continue
        model = parts[3].removesuffix(".toml")
        try:
            data = tomllib.loads(files[path], parse_float=Decimal)
            prices = _model_prices(builder, provider, model, data)
        except (tomllib.TOMLDecodeError, ImportFormatError) as error:
            builder.issue(IssueCode.INVALID_VALUE, provider, model, str(error))
            continue
        if prices:
            builder.add_model(provider, model, prices)
    return builder.build("models-dev-reference", source.revision)
