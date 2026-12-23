import textwrap
from pathlib import Path

import pytest

from usagegate_devtools.config import InvariantGateConfig, find_project_root, load_config
from usagegate_devtools.invariants import RegistryError, document_ids, evaluate, load_registry

DOCUMENT = """
| ID | Invariant | Kind |
|---|---|---|
| **M1** | No floats. | Structural |
| **R2** | Expiry never releases. | Structural |
| **O1 Reservation** | not an ID (step label) | — |
| **Total** | not an ID | — |
"""


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


def make_repo(
    tmp_path: Path,
    *,
    completed: str = '["M0"]',
    implemented: str = "[]",
    owners: str,
    tests: dict[str, str] | None = None,
) -> InvariantGateConfig:
    document = write(tmp_path / "docs" / "INV.md", DOCUMENT)
    registry = write(
        tmp_path / "docs" / "invariants.toml",
        f"""
        milestones = ["M0", "M1", "M3"]
        completed = {completed}
        implemented = {implemented}
        [owners]
        {owners}
        """,
    )
    for relative, content in (tests or {}).items():
        write(tmp_path / relative, content)
    return InvariantGateConfig(
        registry=registry, documents=(document,), test_roots=(tmp_path / "pkg",)
    )


def test_document_ids_ignore_labels_and_detect_duplicates(tmp_path: Path) -> None:
    first = write(tmp_path / "a.md", DOCUMENT)
    second = write(tmp_path / "b.md", "| **R2** | duplicate | x |\n| **S4** | ok | x |\n")
    defined, errors = document_ids([first, second])
    assert set(defined) == {"M1", "R2", "S4"}
    assert errors == ["R2 is defined in both a.md and b.md"]


def test_gate_passes_when_no_owned_invariant_is_due(tmp_path: Path) -> None:
    config = make_repo(tmp_path, owners='M1 = "M1"\nR2 = "M3"')
    report = evaluate(config, tmp_path)
    assert report.passed, report.errors
    assert report.required == frozenset()
    assert "2 defined, 0 required" in report.summary()


def test_completed_milestone_requires_a_marked_test(tmp_path: Path) -> None:
    config = make_repo(tmp_path, completed='["M0", "M1"]', owners='M1 = "M1"\nR2 = "M3"')
    report = evaluate(config, tmp_path)
    assert report.errors == (
        "M1 is owned by completed milestone M1 but no test is marked @pytest.mark.invariant for it",
    )


@pytest.mark.parametrize(
    "test_source",
    [
        """
        import pytest

        @pytest.mark.invariant("M1")
        def test_money() -> None: ...
        """,
        """
        from pytest import mark

        @mark.invariant("M1", "R2")
        class TestMoney: ...
        """,
        """
        import pytest

        pytestmark = [pytest.mark.invariant("M1")]
        """,
    ],
)
def test_marker_forms_count_as_coverage(tmp_path: Path, test_source: str) -> None:
    config = make_repo(
        tmp_path,
        completed='["M0", "M1"]',
        owners='M1 = "M1"\nR2 = "M3"',
        tests={"pkg/tests/test_money.py": test_source},
    )
    report = evaluate(config, tmp_path)
    assert report.passed, report.errors
    assert report.covered["M1"][0].startswith("pkg/tests/test_money.py:")


def test_marker_in_non_test_module_does_not_count(tmp_path: Path) -> None:
    config = make_repo(
        tmp_path,
        completed='["M0", "M1"]',
        owners='M1 = "M1"\nR2 = "M3"',
        tests={"pkg/tests/helpers.py": 'import pytest\nm = pytest.mark.invariant("M1")\n'},
    )
    assert not evaluate(config, tmp_path).passed


def test_unknown_ids_and_non_literal_markers_fail(tmp_path: Path) -> None:
    config = make_repo(
        tmp_path,
        owners='M1 = "M1"\nR2 = "M3"',
        tests={
            "pkg/test_x.py": """
            import pytest
            ID = "M1"

            @pytest.mark.invariant("ZZ9")
            def test_a() -> None: ...

            @pytest.mark.invariant(ID)
            def test_b() -> None: ...

            @pytest.mark.invariant()
            def test_c() -> None: ...
            """
        },
    )
    assert sorted(evaluate(config, tmp_path).errors) == [
        "pkg/test_x.py:11: invariant marker arguments must be one or more string literals",
        "pkg/test_x.py:5: unknown invariant ID ZZ9",
        "pkg/test_x.py:8: invariant marker arguments must be one or more string literals",
    ]


def test_registry_must_match_documents_and_milestones(tmp_path: Path) -> None:
    config = make_repo(
        tmp_path,
        completed='["M0", "M7"]',
        owners='M1 = "M1"\nX9 = "M1"\nR2 = "M99"',
    )
    assert sorted(evaluate(config, tmp_path).errors) == [
        "R2 is owned by unknown milestone M99",
        "completed milestone M7 is not a known milestone",
        "invariants.toml owns X9, which no document defines",
    ]


def test_undocumented_owner_and_unowned_document_id_are_reported(tmp_path: Path) -> None:
    config = make_repo(tmp_path, owners='M1 = "M1"')
    assert evaluate(config, tmp_path).errors == (
        "R2 is documented in INV.md but has no owner in invariants.toml",
    )


def test_implemented_milestone_requires_marked_tests_like_a_completed_one(
    tmp_path: Path,
) -> None:
    config = make_repo(tmp_path, implemented='["M3"]', owners='M1 = "M1"\nR2 = "M3"')
    expected = (
        "R2 is owned by implemented milestone M3 but no test is marked "
        "@pytest.mark.invariant for it"
    )
    assert evaluate(config, tmp_path).errors == (expected,)
    covered = make_repo(
        tmp_path / "covered",
        implemented='["M3"]',
        owners='M1 = "M1"\nR2 = "M3"',
        tests={"pkg/test_r.py": '@pytest.mark.invariant("R2")\ndef test_r(): pass\n'},
    )
    report = evaluate(covered, tmp_path / "covered")
    assert report.passed, report.errors
    assert report.required == frozenset({"R2"})


def test_a_milestone_cannot_be_both_completed_and_implemented(tmp_path: Path) -> None:
    config = make_repo(
        tmp_path, completed='["M0"]', implemented='["M0", "M9"]', owners='M1 = "M1"\nR2 = "M3"'
    )
    assert sorted(evaluate(config, tmp_path).errors) == [
        "implemented milestone M9 is not a known milestone",
        "milestone M0 cannot be both completed and implemented",
    ]


@pytest.mark.parametrize(
    "content",
    [
        'milestones = ["M0"]\ncompleted = []\nimplemented = "M0"\n[owners]\n',
        'completed = []\n[owners]\nM1 = "M1"\n',
        "milestones = []\ncompleted = []\n[owners]\n",
        'milestones = ["M0"]\ncompleted = "M0"\n[owners]\n',
        'milestones = ["M0"]\ncompleted = []\n[owners]\nM1 = 1\n',
    ],
)
def test_malformed_registry_is_rejected(tmp_path: Path, content: str) -> None:
    with pytest.raises(RegistryError):
        load_registry(write(tmp_path / "invariants.toml", content))


def test_repository_registry_is_consistent_with_architecture_documents() -> None:
    """The real docs/invariants.toml must own exactly the IDs the real documents define."""
    root = find_project_root(Path(__file__).resolve())
    report = evaluate(load_config(root).invariants, root)
    assert report.passed, report.errors
    assert {"M1", "R2", "R9", "LS1", "I1", "L1", "S4"} <= report.defined
