import ast
import re
import tomllib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from usagegate_devtools.config import InvariantGateConfig

_DOCUMENT_ID = re.compile(r"^\|\s*\*\*(?P<id>[A-Z]{1,3}\d+)\*\*\s*\|", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class Registry:
    milestones: tuple[str, ...]
    completed: frozenset[str]
    owners: Mapping[str, str]
    # Implemented and tested, acceptance gates (e.g. reference benchmarks) still open. Their
    # invariants are enforced exactly like those of completed milestones.
    implemented: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class MarkerUse:
    location: str
    ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GateReport:
    errors: tuple[str, ...]
    defined: frozenset[str]
    required: frozenset[str]
    covered: Mapping[str, tuple[str, ...]]

    @property
    def passed(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        satisfied = sum(1 for invariant in self.required if self.covered.get(invariant))
        return (
            f"invariants: {len(self.defined)} defined, {len(self.required)} required by completed "
            f"or implemented milestones, {satisfied} of those covered, "
            f"{len(self.defined - self.required)} owned by future milestones"
        )


class RegistryError(Exception):
    """The invariant registry file is malformed."""


def load_registry(path: Path) -> Registry:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    milestones = data.get("milestones")
    completed = data.get("completed")
    implemented = data.get("implemented", [])
    owners = data.get("owners")
    if not _is_string_list(milestones) or not milestones:
        raise RegistryError(f"{path}: 'milestones' must be a non-empty list of strings")
    if not _is_string_list(completed):
        raise RegistryError(f"{path}: 'completed' must be a list of strings")
    if not _is_string_list(implemented):
        raise RegistryError(f"{path}: 'implemented' must be a list of strings")
    if not isinstance(owners, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in owners.items()
    ):
        raise RegistryError(f"{path}: [owners] must map invariant IDs to milestone names")
    return Registry(tuple(milestones), frozenset(completed), dict(owners), frozenset(implemented))


def document_ids(paths: Iterable[Path]) -> tuple[dict[str, str], list[str]]:
    """Map each documented ID to its document name; report IDs defined more than once."""
    defined: dict[str, str] = {}
    errors: list[str] = []
    for path in paths:
        for match in _DOCUMENT_ID.finditer(path.read_text(encoding="utf-8")):
            invariant = match.group("id")
            if invariant in defined:
                errors.append(
                    f"{invariant} is defined in both {defined[invariant]} and {path.name}"
                )
            else:
                defined[invariant] = path.name
    return defined, errors


def scan_markers(test_roots: Iterable[Path], root: Path) -> tuple[list[MarkerUse], list[str]]:
    """Find every ``pytest.mark.invariant(...)`` call in test modules below ``test_roots``."""
    uses: list[MarkerUse] = []
    errors: list[str] = []
    for test_file in _test_files(test_roots):
        display = (
            test_file.relative_to(root).as_posix()
            if test_file.is_relative_to(root)
            else str(test_file)
        )
        tree = ast.parse(test_file.read_text(encoding="utf-8"), filename=display)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _is_invariant_marker(node.func)):
                continue
            location = f"{display}:{node.lineno}"
            ids = [
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
            if node.keywords or not node.args or len(ids) != len(node.args):
                errors.append(
                    f"{location}: invariant marker arguments must be one or more string literals"
                )
                continue
            uses.append(MarkerUse(location, tuple(ids)))
    return uses, errors


def evaluate(config: InvariantGateConfig, root: Path) -> GateReport:
    registry = load_registry(config.registry)
    defined, errors = document_ids(config.documents)
    known_milestones = set(registry.milestones)

    errors.extend(
        f"{invariant} is documented in {document} but has no owner in {config.registry.name}"
        for invariant, document in sorted(defined.items())
        if invariant not in registry.owners
    )
    errors.extend(
        f"{config.registry.name} owns {invariant}, which no document defines"
        for invariant in sorted(registry.owners.keys() - defined.keys())
    )
    errors.extend(
        f"{invariant} is owned by unknown milestone {milestone}"
        for invariant, milestone in sorted(registry.owners.items())
        if milestone not in known_milestones
    )
    errors.extend(
        f"completed milestone {milestone} is not a known milestone"
        for milestone in sorted(registry.completed - known_milestones)
    )
    errors.extend(
        f"implemented milestone {milestone} is not a known milestone"
        for milestone in sorted(registry.implemented - known_milestones)
    )
    errors.extend(
        f"milestone {milestone} cannot be both completed and implemented"
        for milestone in sorted(registry.completed & registry.implemented)
    )

    uses, marker_errors = scan_markers(config.test_roots, root)
    errors.extend(marker_errors)
    covered: dict[str, list[str]] = defaultdict(list)
    for use in uses:
        for invariant in use.ids:
            if invariant in defined:
                covered[invariant].append(use.location)
            else:
                errors.append(f"{use.location}: unknown invariant ID {invariant}")

    enforced = registry.completed | registry.implemented
    required = frozenset(
        invariant
        for invariant, milestone in registry.owners.items()
        if milestone in enforced and invariant in defined
    )
    errors.extend(
        f"{invariant} is owned by "
        f"{'completed' if registry.owners[invariant] in registry.completed else 'implemented'} "
        f"milestone {registry.owners[invariant]} "
        "but no test is marked @pytest.mark.invariant for it"
        for invariant in sorted(required)
        if not covered.get(invariant)
    )
    return GateReport(
        errors=tuple(errors),
        defined=frozenset(defined),
        required=required,
        covered={invariant: tuple(locations) for invariant, locations in covered.items()},
    )


def _is_invariant_marker(func: ast.expr) -> bool:
    if not (isinstance(func, ast.Attribute) and func.attr == "invariant"):
        return False
    mark = func.value
    if isinstance(mark, ast.Name):
        return mark.id == "mark"
    return (
        isinstance(mark, ast.Attribute)
        and mark.attr == "mark"
        and isinstance(mark.value, ast.Name)
        and mark.value.id == "pytest"
    )


def _test_files(test_roots: Iterable[Path]) -> list[Path]:
    files: set[Path] = set()
    for test_root in test_roots:
        if test_root.is_dir():
            files.update(p for p in test_root.rglob("test_*.py") if ".venv" not in p.parts)
    return sorted(files)


def _is_string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)
