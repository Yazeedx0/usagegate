import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from usagegate_core.bounds.profiles import ProfileStatus, load_profiles
from usagegate_core.nonbillable import load_registry

# Strict budgets and unbilled-error proofs rest on E4 experiments (gate G3). Everything shipped as
# verified must cite an evidence file kept in the repository, unchanged since the entry was made.
# An expired entry is safe (it counts as provisional again), but strict budgets then refuse calls,
# so the weekly job fails while there is still time to repeat the experiment.

DATA: Final = "packages/usagegate-core/src/usagegate_core/data"
EVIDENCE: Final = "docs/evidence/e4"
_ID: Final = re.compile(r"X[1-7]-[a-z0-9_-]+-\d{4}-\d{2}-\d{2}-([0-9a-f]{12})")


@dataclass(frozen=True, slots=True)
class _Claim:
    name: str
    experiments: tuple[str, ...]
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class EvidenceReport:
    claims: int
    errors: tuple[str, ...]


def _claims(root: Path) -> Iterator[_Claim]:
    data = root / DATA
    for profile in load_profiles((data / "bound_profiles.json").read_text("utf-8")).profiles:
        if profile.status is ProfileStatus.VERIFIED:
            yield _Claim(profile.profile_id, profile.experiment_ids, profile.expires_at)
    registry = load_registry((data / "non_billable_registry.json").read_text("utf-8"))
    for entry in registry.entries:
        name = f"{entry.provider}.{entry.api} {entry.http_status} {entry.error_type}"
        yield _Claim(name, entry.experiment_ids, entry.expires_at)


def _problem(root: Path, experiment: str) -> str | None:
    match = _ID.fullmatch(experiment)
    if match is None:
        return f"{experiment!r} is not an evidence id"
    path = root / EVIDENCE / f"{experiment}.json"
    if not path.is_file():
        return f"{EVIDENCE}/{experiment}.json is missing"
    if hashlib.sha256(path.read_bytes()).hexdigest()[:12] != match[1]:
        return f"{EVIDENCE}/{experiment}.json changed after it was cited"
    return None


def check(root: Path, *, at: datetime, renew_within: timedelta | None = None) -> EvidenceReport:
    errors = []
    claims = list(_claims(root))
    for claim in claims:
        problems = (_problem(root, experiment) for experiment in claim.experiments)
        errors += [f"{claim.name}: {problem}" for problem in problems if problem]
        if (
            renew_within is not None
            and claim.expires_at is not None
            and claim.expires_at - renew_within <= at
        ):
            state = "expired" if claim.expires_at <= at else "expires"
            errors.append(
                f"{claim.name}: {state} {claim.expires_at:%Y-%m-%d}; repeat its experiment"
            )
    return EvidenceReport(len(claims), tuple(errors))
