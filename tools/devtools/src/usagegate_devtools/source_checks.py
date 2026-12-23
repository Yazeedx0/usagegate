import ast
import io
import re
import tokenize
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from usagegate_devtools.sql_rules import append_only_mutation_findings, session_setting_findings


class Rule(StrEnum):
    FLOAT = "UG001"
    TRUE_DIVISION = "UG002"
    BUILTIN_ROUND = "UG003"
    SESSION_SETTING = "UG010"
    APPEND_ONLY_MUTATION = "UG011"
    OUTSIDE_UNIT_OF_WORK = "UG012"
    MALFORMED_SUPPRESSION = "UG900"
    UNUSED_SUPPRESSION = "UG901"
    SYNTAX = "UG999"


SUPPRESSIBLE: frozenset[Rule] = frozenset(
    {
        Rule.FLOAT,
        Rule.TRUE_DIVISION,
        Rule.BUILTIN_ROUND,
        Rule.SESSION_SETTING,
        Rule.APPEND_ONLY_MUTATION,
    }
)

_EXACT_ARITHMETIC_RULES: frozenset[Rule] = frozenset(
    {Rule.FLOAT, Rule.TRUE_DIVISION, Rule.BUILTIN_ROUND}
)

_SUPPRESSION_MARKER = re.compile(r"#\s*ug:\s*(?P<body>.*)$")
_SUPPRESSION_BODY = re.compile(r"^allow\[(?P<codes>[^\]]*)\]\s+(?P<reason>\S.*)$")
_SQLALCHEMY_MUTATORS = frozenset({"update", "delete"})


@dataclass(frozen=True, slots=True, order=True)
class Violation:
    path: str
    line: int
    column: int
    rule: Rule
    message: str

    def format(self) -> str:
        return f"{self.path}:{self.line}:{self.column + 1}: {self.rule} {self.message}"


def check_source(
    source: str, path: str, append_only_tables: frozenset[str], *, exact_arithmetic: bool = True
) -> list[Violation]:
    """Check one module's source text and return its unsuppressed violations, sorted.

    ``exact_arithmetic`` enables UG001-UG003 (financial modules).
    """
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        return [
            Violation(
                path, error.lineno or 1, max((error.offset or 1) - 1, 0), Rule.SYNTAX, error.msg
            )
        ]
    found = _Visitor(path, _docstring_nodes(tree), _normalize(append_only_tables))
    found.visit(tree)
    if not exact_arithmetic:
        found.violations = [v for v in found.violations if v.rule not in _EXACT_ARITHMETIC_RULES]
    suppressions, malformed = _parse_suppressions(source, path)

    kept: list[Violation] = []
    used: set[tuple[int, Rule]] = set()
    for violation in found.violations:
        key = (violation.line, violation.rule)
        if key in suppressions:
            used.add(key)
        else:
            kept.append(violation)
    unused = [
        Violation(
            path,
            line,
            suppressions[(line, rule)],
            Rule.UNUSED_SUPPRESSION,
            f"suppression of {rule} matches nothing",
        )
        for (line, rule) in sorted(suppressions.keys() - used)
    ]
    return sorted([*kept, *malformed, *unused])


def check_files(
    paths: Iterable[Path],
    root: Path,
    append_only_tables: frozenset[str],
    exact_arithmetic_files: frozenset[Path],
) -> list[Violation]:
    violations: list[Violation] = []
    for path in paths:
        display = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        violations.extend(
            check_source(
                path.read_text(encoding="utf-8"),
                display,
                append_only_tables,
                exact_arithmetic=path in exact_arithmetic_files,
            )
        )
    return violations


def iter_python_files(root: Path, include: Iterable[str]) -> list[Path]:
    """Expand include globs (relative to ``root``) into a sorted, de-duplicated file list."""
    files: set[Path] = set()
    for pattern in include:
        for match in root.glob(pattern):
            if match.is_dir():
                files.update(match.rglob("*.py"))
            elif match.suffix == ".py":
                files.add(match)
    return sorted(files)


def _normalize(tables: frozenset[str]) -> frozenset[str]:
    return frozenset(table.lower() for table in tables)


def _docstring_nodes(tree: ast.Module) -> frozenset[int]:
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
    return frozenset(docstrings)


def _parse_suppressions(
    source: str, path: str
) -> tuple[dict[tuple[int, Rule], int], list[Violation]]:
    """Map (line, rule) to the column of the suppressing comment; collect malformed ones."""
    suppressions: dict[tuple[int, Rule], int] = {}
    malformed: list[Violation] = []
    for token in _comment_tokens(source):
        marker = _SUPPRESSION_MARKER.search(token.string)
        if marker is None:
            continue
        line, column = token.start
        body = _SUPPRESSION_BODY.match(marker.group("body").strip())
        if body is None:
            malformed.append(
                Violation(
                    path,
                    line,
                    column,
                    Rule.MALFORMED_SUPPRESSION,
                    "expected '# ug: allow[UGxxx] <reason>' with a non-empty reason",
                )
            )
            continue
        for code in (part.strip() for part in body.group("codes").split(",")):
            rule = _suppressible_rule(code)
            if rule is None:
                malformed.append(
                    Violation(
                        path,
                        line,
                        column,
                        Rule.MALFORMED_SUPPRESSION,
                        f"'{code}' is not a suppressible rule",
                    )
                )
            else:
                suppressions[(line, rule)] = column
    return suppressions, malformed


def _suppressible_rule(code: str) -> Rule | None:
    try:
        rule = Rule(code)
    except ValueError:
        return None
    return rule if rule in SUPPRESSIBLE else None


def _callable_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _comment_tokens(source: str) -> Iterator[tokenize.TokenInfo]:
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token


@dataclass
class _Visitor(ast.NodeVisitor):
    path: str
    docstrings: frozenset[int]
    append_only_tables: frozenset[str]
    violations: list[Violation] = field(default_factory=list)
    _composed_strings: set[int] = field(default_factory=set)

    def _report(self, node: ast.expr | ast.stmt, rule: Rule, message: str) -> None:
        self.violations.append(Violation(self.path, node.lineno, node.col_offset, rule, message))

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, float | complex):
            self._report(node, Rule.FLOAT, f"non-integer numeric literal {node.value!r}")
        elif (
            isinstance(node.value, str)
            and id(node) not in self.docstrings
            and id(node) not in self._composed_strings
        ):
            self._check_sql(node, node.value)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
                self._composed_strings.add(id(value))
            else:
                parts.append("{}")
        self._check_sql(node, "".join(parts))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "float":
            self._report(node, Rule.FLOAT, "use of the float builtin")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            node.attr == "float"
            and isinstance(node.value, ast.Name)
            and node.value.id == "builtins"
        ):
            self._report(node, Rule.FLOAT, "use of the float builtin")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Div):
            self._report(
                node, Rule.TRUE_DIVISION, "true division produces floats; use Fraction or //"
            )
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.op, ast.Div):
            self._report(
                node, Rule.TRUE_DIVISION, "true division produces floats; use Fraction or //"
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == "round":
            self._report(node, Rule.BUILTIN_ROUND, "builtin round(); use a named rounding helper")
        # SQL belongs to a database unit of work, never an HTTP handler or CLI command.
        path = Path(self.path)
        if (
            "usagegate_server" in path.parts
            and "db" not in path.parts
            and path.name not in {"admission.py", "auth.py"}
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "copy_expert", "exec_driver_sql"}
        ):
            self._report(node, Rule.OUTSIDE_UNIT_OF_WORK, "route SQL through a unit of work")
        table = self._sqlalchemy_mutation_target(node)
        if table is not None:
            self._report(
                node,
                Rule.APPEND_ONLY_MUTATION,
                f"SQLAlchemy mutation of append-only table '{table}'; post a correcting entry",
            )
        self.generic_visit(node)

    def _check_sql(self, node: ast.expr, text: str) -> None:
        for message in session_setting_findings(text):
            self._report(node, Rule.SESSION_SETTING, message)
        for message in append_only_mutation_findings(text, self.append_only_tables):
            self._report(node, Rule.APPEND_ONLY_MUTATION, message)

    def _sqlalchemy_mutation_target(self, call: ast.Call) -> str | None:
        func = call.func
        first_arg = call.args[0] if call.args else None
        if isinstance(func, ast.Name) and func.id in _SQLALCHEMY_MUTATORS:
            return self._table_reference(first_arg)
        if isinstance(func, ast.Attribute):
            if func.attr in _SQLALCHEMY_MUTATORS:
                return self._table_reference(func.value) or self._table_reference(first_arg)
            if func.attr == "on_conflict_do_update":
                return self._insert_target(func.value)
        return None

    def _insert_target(self, expression: ast.expr) -> str | None:
        node: ast.expr = expression
        while True:
            if isinstance(node, ast.Call):
                func = node.func
                if _callable_name(func) == "insert" and node.args:
                    return self._table_reference(node.args[0])
                node = func
            elif isinstance(node, ast.Attribute):
                node = node.value
            else:
                return None

    def _table_reference(self, expression: ast.expr | None) -> str | None:
        if isinstance(expression, ast.Name):
            name = expression.id
        elif isinstance(expression, ast.Attribute):
            name = expression.attr
        else:
            return None
        normalized = name.lower().removesuffix("_table")
        return name if normalized in self.append_only_tables else None
