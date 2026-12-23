import textwrap
from pathlib import Path

import pytest

from usagegate_devtools.cli import EXIT_CONFIG, EXIT_OK, EXIT_VIOLATIONS, main

PYPROJECT = """
[tool.usagegate.source-checks]
include = ["packages/*/src"]
exact-arithmetic = ["packages/core/src"]
append-only-tables = ["postings"]

[tool.usagegate.invariants]
registry = "docs/invariants.toml"
documents = ["docs/INV.md"]
test-roots = ["packages"]
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    tmp_path.joinpath("pyproject.toml").write_text(textwrap.dedent(PYPROJECT))
    docs = tmp_path.joinpath("docs")
    docs.mkdir()
    docs.joinpath("INV.md").write_text("| **M1** | No floats. | Structural |\n")
    docs.joinpath("invariants.toml").write_text(
        'milestones = ["M0", "M1"]\ncompleted = ["M0"]\n[owners]\nM1 = "M1"\n'
    )
    source = tmp_path.joinpath("packages", "core", "src", "core")
    source.mkdir(parents=True)
    source.joinpath("money.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    return tmp_path


def test_source_passes_on_clean_code(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--root", str(repo), "source"]) == EXIT_OK
    assert "source checks: 1 files, 0 violations" in capsys.readouterr().out


def test_source_fails_and_prints_locations(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo.joinpath("packages", "core", "src", "core", "bad.py").write_text("fee = 0.25\n")
    assert main(["--root", str(repo), "source"]) == EXIT_VIOLATIONS
    assert "packages/core/src/core/bad.py:1:7: UG001" in capsys.readouterr().out


def test_floats_are_allowed_outside_financial_modules(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sdk = repo.joinpath("packages", "sdk", "src", "sdk")
    sdk.mkdir(parents=True)
    sdk.joinpath("retry.py").write_text("BACKOFF_SECONDS = 0.5\nsql = 'SET usagegate.org_id = 1'\n")
    assert main(["--root", str(repo), "source"]) == EXIT_VIOLATIONS
    output = capsys.readouterr().out
    assert "UG001" not in output
    assert "packages/sdk/src/sdk/retry.py:2:7: UG010" in output


def test_source_accepts_explicit_paths(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    outside = repo.joinpath("scratch.py")
    outside.write_text('q = "UPDATE postings SET x = 1"\n')
    assert main(["--root", str(repo), "source", str(outside)]) == EXIT_VIOLATIONS
    assert "scratch.py:1:5: UG011" in capsys.readouterr().out


def test_invariants_pass_and_fail(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--root", str(repo), "invariants"]) == EXIT_OK
    registry = repo.joinpath("docs", "invariants.toml")
    registry.write_text(
        registry.read_text().replace('completed = ["M0"]', 'completed = ["M0", "M1"]')
    )
    assert main(["--root", str(repo), "invariants"]) == EXIT_VIOLATIONS
    assert "error: M1 is owned by completed milestone M1" in capsys.readouterr().out


def test_missing_configuration_is_a_configuration_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tmp_path.joinpath("pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert main(["--root", str(tmp_path), "source"]) == EXIT_CONFIG
    assert "no [tool.usagegate] table" in capsys.readouterr().err
