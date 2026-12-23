from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

from usagegate_core.pricing.catalog import PriceCatalog


class IssueCode(StrEnum):
    UNSUPPORTED_MATCH = "unsupported_match"
    """A model-matching expression cannot be translated (model still reachable by exact id)."""
    UNSUPPORTED_CONSTRAINT = "unsupported_constraint"
    """A price constraint UsageGate cannot represent (e.g. time-of-day); the entry is skipped."""
    UNSUPPORTED_PRICE_KEY = "unsupported_price_key"
    """An upstream price with no UsageGate dimension; it is not imported."""
    AMBIGUOUS_LEAF_PRICE = "ambiguous_leaf_price"
    """Several incomparable priced ancestors give different prices; the leaf stays unpriced."""
    OMITTED_UNKNOWN_START = "omitted_unknown_start"
    """An undated price period ending before upstream publication; its start is unknown."""
    INVALID_IDENTIFIER = "invalid_identifier"
    INVALID_VALUE = "invalid_value"
    AMBIGUOUS_MODEL_NAME = "ambiguous_model_name"
    """The same alias/prefix resolves to several models; resolution refuses it at runtime."""
    UNMAPPED_MODEL = "unmapped_model"
    """A reference-source model does not resolve to any primary catalog model."""
    DUPLICATE_MODEL = "duplicate_model"
    """Several reference entries resolve to the same model; the first (sorted) is used."""


class ImportFormatError(ValueError):
    """The upstream file violates its expected schema; nothing is imported."""


@dataclass(frozen=True, slots=True, order=True)
class ImportIssue:
    code: IssueCode
    provider: str
    model: str
    detail: str


@dataclass(frozen=True, slots=True)
class ImportReport:
    source_id: str
    revision: str
    models_imported: tuple[tuple[str, int], ...]
    """(provider, number of models) imported."""
    rules: int
    issues: tuple[ImportIssue, ...]

    def counts_by_code(self) -> dict[str, int]:
        return dict(sorted(Counter(issue.code.value for issue in self.issues).items()))

    def to_json_dict(self) -> dict[str, object]:
        return {
            "source_id": self.source_id,
            "revision": self.revision,
            "models_imported": dict(self.models_imported),
            "rules": self.rules,
            "issue_counts": self.counts_by_code(),
            "issues": [
                {"code": i.code.value, "provider": i.provider, "model": i.model, "detail": i.detail}
                for i in self.issues
            ],
        }


@dataclass(frozen=True, slots=True)
class ImportResult:
    catalog: PriceCatalog
    report: ImportReport
    partitions: tuple[PriceCatalog, ...] = ()
    """Reference sources only: base prices plus one attribute family of variants each.

    A reference source prices e.g. batch and flex separately but defines no price for both
    together, so the variants cannot share one unambiguous catalog. Each partition is compared
    on its own; ``catalog`` then holds only the unconditional base prices.
    """

    def comparison_catalogs(self) -> tuple[PriceCatalog, ...]:
        return (self.catalog, *self.partitions)
