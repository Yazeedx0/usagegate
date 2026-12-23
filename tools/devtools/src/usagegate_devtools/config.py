import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    """The repository configuration is missing or malformed."""


@dataclass(frozen=True, slots=True)
class SourceCheckConfig:
    include: tuple[str, ...]
    exact_arithmetic: tuple[str, ...]
    append_only_tables: frozenset[str]


@dataclass(frozen=True, slots=True)
class InvariantGateConfig:
    registry: Path
    documents: tuple[Path, ...]
    test_roots: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    root: Path
    source_checks: SourceCheckConfig
    invariants: InvariantGateConfig


def find_project_root(start: Path) -> Path:
    """Return the nearest ancestor of ``start`` whose pyproject.toml has ``[tool.usagegate]``."""
    for candidate in (start, *start.parents):
        pyproject = candidate.joinpath("pyproject.toml")
        if pyproject.is_file() and "usagegate" in _read_toml(pyproject).get("tool", {}):
            return candidate
    raise ConfigError(f"no pyproject.toml with [tool.usagegate] found at or above {start}")


def load_config(root: Path) -> ProjectConfig:
    tool = _read_toml(root.joinpath("pyproject.toml")).get("tool", {}).get("usagegate")
    if not isinstance(tool, dict):
        raise ConfigError(f"{root}/pyproject.toml has no [tool.usagegate] table")
    source = _table(tool, "source-checks")
    gate = _table(tool, "invariants")
    return ProjectConfig(
        root=root,
        source_checks=SourceCheckConfig(
            include=_strings(source, "include"),
            exact_arithmetic=_strings(source, "exact-arithmetic"),
            append_only_tables=frozenset(_strings(source, "append-only-tables")),
        ),
        invariants=InvariantGateConfig(
            registry=root.joinpath(_string(gate, "registry")),
            documents=tuple(root.joinpath(p) for p in _strings(gate, "documents")),
            test_roots=tuple(root.joinpath(p) for p in _strings(gate, "test-roots")),
        ),
    )


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _table(parent: dict[str, Any], key: str) -> dict[str, Any]:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"[tool.usagegate.{key}] is missing or not a table")
    return value


def _string(table: dict[str, Any], key: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"'{key}' must be a non-empty string")
    return value


def _strings(table: dict[str, Any], key: str) -> tuple[str, ...]:
    value = table.get(key)
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"'{key}' must be a list of non-empty strings")
    return tuple(value)
