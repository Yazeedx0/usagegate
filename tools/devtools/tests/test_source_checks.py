import textwrap
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from usagegate_devtools.source_checks import Rule, check_files, check_source, iter_python_files

TABLES = frozenset({"journal", "postings"})


def rules(source: str) -> list[tuple[Rule, int]]:
    return [(v.rule, v.line) for v in check_source(textwrap.dedent(source), "m.py", TABLES)]


class TestFloat:
    @pytest.mark.parametrize(
        "source",
        [
            "x = 0.5",
            "x = 1e3",
            "x = 2j",
            "x = float(y)",
            "def f(a: float) -> int: ...",
            "isinstance(v, float)",
            "import builtins\nx = builtins.float('1')",
        ],
    )
    def test_reports_float(self, source: str) -> None:
        assert Rule.FLOAT in {rule for rule, _ in rules(source)}

    @given(
        st.lists(st.integers(min_value=0, max_value=10**30), min_size=1, max_size=5),
        st.lists(st.sampled_from(["+", "-", "*", "//", "%"]), min_size=4, max_size=4),
    )
    def test_integer_arithmetic_is_clean(self, numbers: list[int], operators: list[str]) -> None:
        expression = str(numbers[0])
        for number, operator in zip(numbers[1:], operators, strict=False):
            expression += f" {operator} {number}"
        assert rules(f"x = {expression}") == []

    @given(st.floats(allow_nan=False, allow_infinity=False))
    def test_every_float_literal_is_reported(self, value: float) -> None:
        literal = repr(abs(value))
        assert (Rule.FLOAT, 1) in rules(f"x = {literal}")

    def test_fraction_and_decimal_strings_are_clean(self) -> None:
        source = """
            from decimal import Decimal
            from fractions import Fraction
            price = Fraction(37_500_000, 1_000_000) * 3
            parsed = Decimal("0.0375")
        """
        assert rules(source) == []


class TestDivisionAndRounding:
    def test_reports_true_division_and_augmented_division(self) -> None:
        source = """
            a = 1 / 3
            b = 7
            b /= 2
        """
        assert rules(source) == [(Rule.TRUE_DIVISION, 2), (Rule.TRUE_DIVISION, 4)]

    def test_floor_division_is_clean(self) -> None:
        assert rules("a = 7 // 2\nb = -7 // 2") == []

    def test_reports_builtin_round_but_not_methods(self) -> None:
        source = """
            a = round(x)
            b = money.round_half_even(x)
        """
        assert rules(source) == [(Rule.BUILTIN_ROUND, 2)]


class TestSqlInPython:
    def test_reports_session_setting_in_string(self) -> None:
        assert rules('conn.execute("SET usagegate.org_id = %s", (org,))') == [
            (Rule.SESSION_SETTING, 1)
        ]

    def test_accepts_transaction_local_setting(self) -> None:
        source = """conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (org,))"""
        assert rules(source) == []

    def test_checks_fstrings_as_a_whole(self) -> None:
        source = 'conn.execute(f"UPDATE postings SET reason = {reason!r}")'
        assert rules(source) == [(Rule.APPEND_ONLY_MUTATION, 1)]

    def test_docstrings_are_not_sql(self) -> None:
        source = '''
            def f() -> None:
                """SET the value; UPDATE postings is mentioned in prose only."""
        '''
        assert rules(source) == []

    def test_implicitly_concatenated_literals_are_checked_together(self) -> None:
        source = """
            sql = (
                "DELETE FROM "
                "journal WHERE true"
            )
        """
        assert rules(source) == [(Rule.APPEND_ONLY_MUTATION, 3)]


class TestSqlAlchemyMutation:
    @pytest.mark.parametrize(
        "source",
        [
            "stmt = update(postings).values(x=1)",
            "stmt = sa.delete(journal)",
            "stmt = tables.postings.update()",
            "stmt = postings_table.delete()",
            "stmt = insert(journal).values(v).on_conflict_do_update(index_elements=[c], set_=s)",
        ],
    )
    def test_reports_mutation(self, source: str) -> None:
        assert rules(source) == [(Rule.APPEND_ONLY_MUTATION, 1)]

    @pytest.mark.parametrize(
        "source",
        [
            "stmt = insert(postings).values(v)",
            "stmt = insert(journal).values(v).on_conflict_do_nothing()",
            "stmt = update(budget_counters).values(x=1)",
            "stmt = select(postings)",
            "counters.update({'a': 1})",
        ],
    )
    def test_accepts_non_mutation(self, source: str) -> None:
        assert rules(source) == []


class TestSuppressions:
    def test_suppression_with_reason_silences_rule_on_that_line(self) -> None:
        source = "delay = 0.5  # ug: allow[UG001] retry backoff seconds, not money\n"
        assert rules(source) == []

    def test_suppression_does_not_leak_to_other_lines_or_rules(self) -> None:
        source = """
            a = 0.5  # ug: allow[UG001] timeout seconds
            b = 0.5
            c = 1 / 2  # ug: allow[UG001] wrong rule
        """
        assert rules(source) == [
            (Rule.FLOAT, 3),
            (Rule.TRUE_DIVISION, 4),
            (Rule.UNUSED_SUPPRESSION, 4),
        ]

    def test_multiple_codes_in_one_suppression(self) -> None:
        source = "x = 1.0 / y  # ug: allow[UG001, UG002] ratio for a log message only\n"
        assert rules(source) == []

    @pytest.mark.parametrize(
        "comment",
        [
            "# ug: allow[UG001]",
            "# ug: allow[UG001]   ",
            "# ug: allow UG001 reason",
            "# ug: allow[UG999] cannot suppress parse errors",
            "# ug: allow[UG901] cannot suppress the suppression checks",
            "# ug: allow[XYZ] nonsense",
        ],
    )
    def test_malformed_suppressions_are_violations(self, comment: str) -> None:
        assert (Rule.MALFORMED_SUPPRESSION, 1) in rules(f"x = 0.5  {comment}\n")

    def test_unused_suppression_is_a_violation(self) -> None:
        assert rules("x = 1  # ug: allow[UG001] stale exception\n") == [
            (Rule.UNUSED_SUPPRESSION, 1)
        ]


def test_syntax_errors_are_reported_not_raised() -> None:
    assert rules("def broken(:\n") == [(Rule.SYNTAX, 1)]


def test_violation_format_is_editor_clickable() -> None:
    (violation,) = check_source("x = 0.5\n", "pkg/mod.py", TABLES)
    assert violation.format() == "pkg/mod.py:1:5: UG001 non-integer numeric literal 0.5"


def test_file_discovery_expands_globs_and_deduplicates(tmp_path: Path) -> None:
    for relative in (
        "packages/a/src/a/x.py",
        "packages/b/src/b/y.py",
        "packages/b/src/b/notes.txt",
    ):
        target = tmp_path.joinpath(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n")
    files = iter_python_files(tmp_path, ["packages/*/src", "packages/a/src/a/x.py"])
    assert [f.relative_to(tmp_path).as_posix() for f in files] == [
        "packages/a/src/a/x.py",
        "packages/b/src/b/y.py",
    ]
    assert iter_python_files(tmp_path, ["missing/*/src"]) == []


def test_check_files_reports_paths_relative_to_root(tmp_path: Path) -> None:
    module = tmp_path.joinpath("pkg", "m.py")
    module.parent.mkdir()
    module.write_text("x = round(1)\n")
    (violation,) = check_files([module], tmp_path, TABLES, frozenset({module}))
    assert violation.path == "pkg/m.py"
    assert violation.rule is Rule.BUILTIN_ROUND
    assert check_files([module], tmp_path, TABLES, frozenset()) == []


def test_non_financial_modules_skip_exact_arithmetic_rules_but_not_sql_rules() -> None:
    source = "timeout = 2.5\nratio = a / b\nn = round(x)\nq = 'DELETE FROM postings'\n"
    found = check_source(source, "m.py", TABLES, exact_arithmetic=False)
    assert [(v.rule, v.line) for v in found] == [(Rule.APPEND_ONLY_MUTATION, 4)]


def test_exact_arithmetic_suppression_in_non_financial_module_is_unused() -> None:
    source = "timeout = 2.5  # ug: allow[UG001] seconds\n"
    found = check_source(source, "m.py", TABLES, exact_arithmetic=False)
    assert [v.rule for v in found] == [Rule.UNUSED_SUPPRESSION]


def test_server_sql_requires_a_unit_of_work() -> None:
    source = 'conn.execute("SELECT * FROM reservations")'
    prefix = "packages/usagegate-server/src/usagegate_server/"
    assert [v.rule for v in check_source(source, prefix + "api.py", TABLES)] == [
        Rule.OUTSIDE_UNIT_OF_WORK
    ]
    assert not check_source(source, prefix + "admission.py", TABLES)
