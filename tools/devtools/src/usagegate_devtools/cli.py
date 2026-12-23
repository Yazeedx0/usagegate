import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from usagegate_devtools import catalog, evidence
from usagegate_devtools.config import ConfigError, ProjectConfig, find_project_root, load_config
from usagegate_devtools.invariants import RegistryError, evaluate
from usagegate_devtools.source_checks import check_files, iter_python_files

EXIT_OK = 0
EXIT_VIOLATIONS = 1
EXIT_CONFIG = 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="usagegate-devtools", description=__doc__)
    parser.add_argument("--root", type=Path, help="repository root (default: auto-detect)")
    commands = parser.add_subparsers(dest="command", required=True)
    source = commands.add_parser("source", help="financial-safety rules over production code")
    source.add_argument("paths", nargs="*", type=Path, help="files to check (default: configured)")
    commands.add_parser("invariants", help="invariant registry and test coverage gate")
    catalog_parser = commands.add_parser(
        "catalog", help="pinned upstream pricing catalog (ADR-0016)"
    )
    catalog_parser.add_argument(
        "action",
        choices=["fetch", "build", "check"],
        help="fetch: download pinned sources (network); build: regenerate artifacts offline; "
        "check: fail if committed artifacts differ from an offline rebuild",
    )
    evidence_parser = commands.add_parser(
        "evidence", help="verified bound profiles and unbilled errors cite unchanged evidence"
    )
    evidence_parser.add_argument(
        "--renew-within", type=int, metavar="DAYS", help="also fail for evidence that expires"
    )
    args = parser.parse_args(argv)

    try:
        root = (args.root or find_project_root(Path.cwd())).resolve()
        config = load_config(root)
        if args.command == "source":
            return _run_source(config, [p.resolve() for p in args.paths])
        if args.command == "catalog":
            return _run_catalog(config.root, args.action)
        if args.command == "evidence":
            return _run_evidence(config.root, args.renew_within)
        return _run_invariants(config)
    except (ConfigError, RegistryError, OSError, catalog.CatalogBuildError) as error:
        print(f"usagegate-devtools: {error}", file=sys.stderr)  # noqa: T201 - CLI output
        return EXIT_CONFIG


def _run_source(config: ProjectConfig, paths: list[Path]) -> int:
    checks = config.source_checks
    files = paths or iter_python_files(config.root, checks.include)
    exact = frozenset(iter_python_files(config.root, checks.exact_arithmetic))
    violations = check_files(files, config.root, checks.append_only_tables, exact)
    for violation in violations:
        print(violation.format())  # noqa: T201 - CLI output
    print(f"source checks: {len(files)} files, {len(violations)} violations")  # noqa: T201
    return EXIT_VIOLATIONS if violations else EXIT_OK


def _run_catalog(root: Path, action: str) -> int:
    if action == "fetch":
        for line in catalog.fetch(root):
            print(line)  # noqa: T201 - CLI output
        return EXIT_OK
    output = catalog.build(root)
    if action == "build":
        catalog.write(root, output)
        print(f"catalog: wrote {len(output.files)} artifacts")  # noqa: T201 - CLI output
        return EXIT_OK
    stale = catalog.stale_artifacts(root, output)
    for path in stale:
        print(f"stale: {path} differs from an offline rebuild")  # noqa: T201 - CLI output
    print(f"catalog: {len(output.files) - len(stale)}/{len(output.files)} artifacts reproducible")  # noqa: T201
    return EXIT_VIOLATIONS if stale else EXIT_OK


def _run_evidence(root: Path, renew_within: int | None) -> int:
    report = evidence.check(
        root,
        at=datetime.now(UTC),
        renew_within=None if renew_within is None else timedelta(days=renew_within),
    )
    for error in report.errors:
        print(f"error: {error}")  # noqa: T201 - CLI output
    print(f"evidence: {report.claims} verified claims, {len(report.errors)} problems")  # noqa: T201
    return EXIT_VIOLATIONS if report.errors else EXIT_OK


def _run_invariants(config: ProjectConfig) -> int:
    report = evaluate(config.invariants, config.root)
    for error in report.errors:
        print(f"error: {error}")  # noqa: T201 - CLI output
    print(report.summary())  # noqa: T201 - CLI output
    return EXIT_OK if report.passed else EXIT_VIOLATIONS


if __name__ == "__main__":
    sys.exit(main())
