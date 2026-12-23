import re
from collections.abc import Iterator

_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)

_IDENT = r'(?:"?[A-Za-z_][\w$]*"?\s*\.\s*)?"?(?P<table>[A-Za-z_][\w$]*)"?'

_SET = re.compile(r"^SET\s+(?P<scope>[A-Za-z_]+)", re.IGNORECASE)
_TRANSACTION_SCOPED_SET = frozenset({"local", "transaction", "constraints"})
_RESET = re.compile(r"^RESET\b", re.IGNORECASE)
_SET_CONFIG = re.compile(r"\bset_config\s*\(", re.IGNORECASE)
_TRANSACTION_LOCAL_TRUE = frozenset({"true", "'true'"})
_SET_CONFIG_ARITY = 3  # set_config(setting_name, new_value, is_local)

_UPDATE = re.compile(rf"\bUPDATE\s+(?:ONLY\s+)?{_IDENT}", re.IGNORECASE)
_DELETE = re.compile(rf"\bDELETE\s+FROM\s+(?:ONLY\s+)?{_IDENT}", re.IGNORECASE)
_MERGE = re.compile(rf"\bMERGE\s+INTO\s+(?:ONLY\s+)?{_IDENT}", re.IGNORECASE)
_INSERT = re.compile(rf"\bINSERT\s+INTO\s+{_IDENT}", re.IGNORECASE)
_DO_UPDATE = re.compile(r"\bDO\s+UPDATE\b", re.IGNORECASE)
_DISABLE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_IDENT}\s+DISABLE\s+(?:TRIGGER|RULE)\b",
    re.IGNORECASE,
)
_DROP_TRIGGER = re.compile(
    rf"\bDROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?\S+\s+ON\s+(?:ONLY\s+)?{_IDENT}", re.IGNORECASE
)
_TRUNCATE = re.compile(r"\bTRUNCATE\s+(?:TABLE\s+)?(?P<targets>[^;]+)", re.IGNORECASE)
_TRUNCATE_TARGET = re.compile(rf"^\s*(?:ONLY\s+)?{_IDENT}", re.IGNORECASE)


def session_setting_findings(sql: str) -> list[str]:
    """Return one message per session-scoped setting in ``sql`` (UG010)."""
    findings: list[str] = []
    for statement in _statements(sql):
        set_match = _SET.match(statement)
        if set_match and set_match.group("scope").lower() not in _TRANSACTION_SCOPED_SET:
            findings.append(
                "session-scoped SET leaks across pooled connections; "
                "use SET LOCAL or set_config(name, value, true) inside a transaction"
            )
        if _RESET.match(statement):
            findings.append("session-level RESET; settings must be transaction-local")
        findings.extend(_set_config_findings(statement))
    return findings


def append_only_mutation_findings(sql: str, tables: frozenset[str]) -> list[str]:
    """Return one message per mutation of an append-only table in ``sql`` (UG011)."""
    findings: list[str] = []
    for statement in _statements(sql):
        for verb, pattern in (
            ("UPDATE", _UPDATE),
            ("DELETE", _DELETE),
            ("MERGE", _MERGE),
            ("ALTER TABLE ... DISABLE", _DISABLE),
            ("DROP TRIGGER", _DROP_TRIGGER),
        ):
            findings.extend(
                f"{verb} on append-only table '{table}'; post a correcting entry instead"
                for table in _matched_tables(pattern, statement, tables)
            )
        if _DO_UPDATE.search(statement):
            findings.extend(
                f"INSERT ... ON CONFLICT DO UPDATE mutates append-only table '{table}'"
                for table in _matched_tables(_INSERT, statement, tables)
            )
        findings.extend(
            f"TRUNCATE of append-only table '{table}'"
            for table in _truncated_tables(statement, tables)
        )
    return findings


def _statements(sql: str) -> Iterator[str]:
    without_comments = _LINE_COMMENT.sub(" ", _BLOCK_COMMENT.sub(" ", sql))
    for statement in without_comments.split(";"):
        stripped = statement.strip()
        if stripped:
            yield stripped


def _matched_tables(pattern: re.Pattern[str], statement: str, tables: frozenset[str]) -> list[str]:
    return [
        match.group("table")
        for match in pattern.finditer(statement)
        if match.group("table").lower() in tables
    ]


def _truncated_tables(statement: str, tables: frozenset[str]) -> list[str]:
    found: list[str] = []
    for match in _TRUNCATE.finditer(statement):
        for target in match.group("targets").split(","):
            target_match = _TRUNCATE_TARGET.match(target)
            if target_match and target_match.group("table").lower() in tables:
                found.append(target_match.group("table"))
    return found


def _set_config_findings(statement: str) -> list[str]:
    findings: list[str] = []
    for match in _SET_CONFIG.finditer(statement):
        arguments = _call_arguments(statement, match.end() - 1)
        if arguments is None or len(arguments) != _SET_CONFIG_ARITY:
            findings.append("set_config call could not be verified as transaction-local")
        elif arguments[2].lower() not in _TRANSACTION_LOCAL_TRUE:
            findings.append(
                "set_config must pass literal true as is_local; "
                f"got {arguments[2]!r}, which can leak across pooled connections"
            )
    return findings


def _call_arguments(text: str, open_paren: int) -> list[str] | None:
    """Split the argument list of the call whose '(' is at ``open_paren``.

    Respects nested parentheses and single-quoted SQL literals ('' escapes). Returns None if
    the call is not terminated within ``text``.
    """
    arguments: list[str] = []
    current: list[str] = []
    depth = 0
    in_literal = False
    index = open_paren + 1
    while index < len(text):
        char = text[index]
        if in_literal:
            current.append(char)
            if char == "'":
                if text[index + 1 : index + 2] == "'":
                    current.append("'")
                    index += 1
                else:
                    in_literal = False
        elif char == "'":
            in_literal = True
            current.append(char)
        elif char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            if depth == 0:
                arguments.append("".join(current).strip())
                return arguments
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            arguments.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    return None
