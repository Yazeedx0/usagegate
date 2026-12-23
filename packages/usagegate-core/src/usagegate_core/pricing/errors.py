from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from usagegate_core.pricing.attributes import Unresolved


class PricingError(Exception):
    """Base class for every pricing failure."""


class InvalidCatalogEntryError(PricingError, ValueError):
    """A single catalog value object (rule, tier, period, source, ...) is malformed."""


class CatalogValidationError(PricingError):
    """A catalog (or a stack of catalogs) is internally inconsistent or ambiguous."""

    def __init__(self, catalog_id: str, problems: Sequence[str]) -> None:
        self.catalog_id = catalog_id
        self.problems = tuple(problems)
        listing = "\n  - ".join(self.problems)
        super().__init__(f"catalog {catalog_id!r} is invalid:\n  - {listing}")


class SnapshotFormatError(PricingError):
    """A serialized catalog snapshot does not satisfy the import contract."""

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        super().__init__(f"{path}: {message}")


class UnknownModelError(PricingError):
    """No catalog in the stack knows the provider/model pair."""

    def __init__(self, provider: str, model: str) -> None:
        self.provider = provider
        self.model = model
        super().__init__(f"no price catalog knows model {model!r} for provider {provider!r}")


class AmbiguousModelError(PricingError):
    """A model name resolves to more than one catalog model; nothing is guessed."""

    def __init__(self, provider: str, model: str, candidates: Sequence[str]) -> None:
        self.candidates = tuple(sorted(candidates))
        super().__init__(
            f"model {model!r} for provider {provider!r} matches several catalog models: "
            f"{', '.join(self.candidates)}"
        )


class MissingPriceError(PricingError):
    """The model is known, but some billed dimensions cannot be priced.

    ``unresolved`` says why, per dimension (``usagegate_core.pricing.attributes.Unresolved``),
    so that downstream accounting can record the exposure as unpriced instead of guessing.
    """

    def __init__(
        self,
        provider: str,
        model: str,
        dimensions: Sequence[str],
        unresolved: "Sequence[Unresolved]" = (),
    ) -> None:
        self.provider = provider
        self.model = model
        self.dimensions = tuple(dimensions)
        self.unresolved = tuple(unresolved)
        reasons = sorted({u.reason.value for u in self.unresolved})
        suffix = f" ({', '.join(reasons)})" if reasons else ""
        super().__init__(
            f"no effective price for {provider}/{model} dimension(s): "
            f"{', '.join(self.dimensions)}{suffix}"
        )


class AmbiguousPriceError(PricingError):
    """Several equally specific rules apply. Validation prevents this; kept as a runtime guard."""


class ReproducibilityError(PricingError):
    """Re-pricing a stored record did not reproduce it bit for bit (M8)."""
