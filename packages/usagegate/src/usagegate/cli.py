# ruff: noqa: S603, S607, T201, PLR2004, PLR0912, PLR0915, S310, S108, TRY300


import argparse
import contextlib
import datetime as dt
import decimal
import getpass
import hashlib
import hmac
import importlib.metadata
import json
import os
import platform
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from typing import IO, Any
from urllib.parse import unquote, urlsplit

# UsageGate deployment CLI: demo, init, lifecycle, doctor, backup/restore and upgrade.


MODE_DEMO = "demo"
MODE_SINGLE = "single"
MODE_EXTERNAL = "external"
MODE_KUBERNETES = "kubernetes"
VALID_MODES = (MODE_DEMO, MODE_SINGLE, MODE_EXTERNAL, MODE_KUBERNETES)
DEFAULT_PORT = 8491
DEFAULT_DIR = Path.home() / ".usagegate"
NANO_USD = 1_000_000_000
WEAK_SECRETS = {
    "",
    "changeme",
    "change-me",
    "password",
    "postgres",
    "usagegate",
    "usagegate_demo",
    "secret",
}


class CliError(RuntimeError):
    """A command failed with an actionable message for the operator."""


_PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MIN_ADMIN_PASSWORD = 14
WORKER_STALE_SECONDS = 120


def _confirm(args: argparse.Namespace, action: str, expect: str) -> None:
    """Require --yes, or a typed confirmation on a terminal, before something irreversible."""
    if getattr(args, "yes", False):
        return
    if not sys.stdin.isatty():
        raise CliError(f"{action.rstrip('.')}. Nothing was changed; re-run with --yes to confirm.")
    print(action)
    if input(f"Type '{expect}' to continue: ").strip() != expect:
        raise CliError("cancelled; nothing was changed")


def _usd_to_nano(text: str) -> int:
    """Exact decimal USD to integer nano-USD; a fraction below one nano-USD is refused."""
    try:
        amount = decimal.Decimal(text.strip())
    except decimal.InvalidOperation as error:
        raise CliError(f"not a decimal USD amount: {text!r}") from error
    nano = amount * NANO_USD
    if not amount.is_finite() or amount < 0 or nano != nano.to_integral_value():
        raise CliError(f"{text!r} is not a non-negative USD amount with at most 9 decimals")
    return int(nano)


def _version() -> str:
    try:
        return importlib.metadata.version("usagegate")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.1"


def _repo_root() -> Path | None:
    candidate = Path(__file__).resolve().parents[4]
    if (candidate / "compose.yaml").is_file() and (candidate / "Dockerfile").is_file():
        return candidate
    return None


def _template(name: str) -> str:
    packaged_name = "env.example" if name == ".env.example" else name
    packaged = Path(__file__).resolve().parent / "templates" / packaged_name
    if packaged.is_file():
        return packaged.read_text()
    root = _repo_root()
    if root is not None and (root / name).is_file():
        return (root / name).read_text()
    raise CliError(f"missing deployment template {name}; reinstall the usagegate package")


def _render_compose(template_name: str, source_root: Path | None) -> str:
    text = _template(template_name)
    if source_root is not None:
        return text.replace("context: .", f"context: {source_root}")
    # No checkout available (package installed from npm/PyPI): use a published/prebuilt image.
    lines = text.splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped == "build:" and indent >= 2:
            index += 1
            while index < len(lines):
                child = lines[index]
                child_indent = len(child) - len(child.lstrip())
                if child.strip() and child_indent <= indent:
                    break
                index += 1
            continue
        output.append(line)
        index += 1
    return "\n".join(output) + "\n"


def _load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _env_quote(value: str) -> str:
    """Single-quote values that Compose would otherwise split, expand or cut at a comment."""
    if value and all(ch.isalnum() or ch in "-_.:/@%+=,~" for ch in value):
        return value
    if value == "":
        return value
    if "'" in value or "\n" in value:
        raise CliError("an environment value may not contain a single quote or a line break")
    return f"'{value}'"


def _write_env(path: Path, values: dict[str, str], *, template: str = ".env.example") -> None:
    lines = _template(template).splitlines()
    written: set[str] = set()
    output: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in values:
                output.append(f"{key}={_env_quote(values[key])}")
                written.add(key)
                continue
        output.append(line)
    extra = {key: value for key, value in values.items() if key not in written}
    if extra:
        output.append("")
        output.append(
            "# --- generated ---------------------------------------------------------------"
        )
        output.extend(f"{key}={_env_quote(value)}" for key, value in sorted(extra.items()))
    data = "\n".join(output) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    temp.replace(path)
    path.chmod(0o600)


def _new_secret(nbytes: int = 24) -> str:
    return secrets.token_hex(nbytes)


def _password_from_dsn(dsn: str) -> str:
    try:
        password = urlsplit(dsn).password
    except ValueError:
        return ""
    return unquote(password) if password else ""


def _run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
    capture: bool = False,
    stdout: IO[bytes] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a command. ``stdout`` streams binary output (a dump) to a file instead of memory."""
    merged = os.environ.copy()
    if env:
        merged.update(env)
    result = subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        env=merged,
        input=input_bytes,
        capture_output=capture and stdout is None,
        stdout=stdout,
        stderr=subprocess.PIPE if stdout is not None else None,
        check=False,
    )
    if check and result.returncode != 0:
        detail = ""
        if capture or stdout is not None:
            detail = (result.stderr or result.stdout or b"").decode(errors="replace").strip()
        raise CliError(f"command failed ({result.returncode}): {' '.join(command)}\n{detail}")
    return result


def _which(name: str) -> str | None:
    return shutil.which(name)


def _free_port(port: int) -> bool:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def _find_free_port(start: int = DEFAULT_PORT) -> int:
    port = start
    while port < start + 100:
        if _free_port(port):
            return port
        port += 1
    raise CliError(f"no free port found starting at {start}")


class Workspace:
    def __init__(self, directory: Path) -> None:
        self.dir = directory.expanduser().resolve()
        self.env_file = self.dir / ".env"
        self.compose_file = self.dir / "compose.yaml"
        self.env = _load_env(self.env_file)
        self.mode = self.env.get("USAGEGATE_MODE", "")
        self.project = self.env.get("USAGEGATE_PROJECT", "usagegate")
        self.port = int(self.env.get("USAGEGATE_PORT", str(DEFAULT_PORT)) or DEFAULT_PORT)

    def require_configured(self) -> None:
        if not self.env_file.is_file() or not self.compose_file.is_file():
            raise CliError(
                f"{self.dir} is not initialized; run `usagegate init --dir {self.dir}` first"
            )

    def compose(
        self,
        *args: str,
        capture: bool = False,
        input_bytes: bytes | None = None,
        check: bool = True,
        extra_env: dict[str, str] | None = None,
        stdout: IO[bytes] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        command = [
            "docker",
            "compose",
            "--project-name",
            self.project,
            "--env-file",
            str(self.env_file),
            "-f",
            str(self.compose_file),
            *args,
        ]
        return _run(
            command,
            cwd=self.dir,
            capture=capture,
            input_bytes=input_bytes,
            check=check,
            env=extra_env,
            stdout=stdout,
        )

    def compose_available(self) -> bool:
        return _which("docker") is not None


def _db_name(workspace: Workspace) -> str:
    if workspace.mode == MODE_DEMO:
        return "usagegate_demo"
    return workspace.env.get("USAGEGATE_DB_NAME", "usagegate")


def _url(workspace: Workspace) -> str:
    return f"http://localhost:{workspace.port}"


def _wait_ready(workspace: Workspace, timeout_s: int = 180) -> bool:
    deadline = time.monotonic() + timeout_s
    url = f"{_url(workspace)}/readyz"
    while time.monotonic() < deadline:
        try:
            if workspace.mode == MODE_DEMO:
                # The demo database is seeded by the init container; check container state first.
                pass
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.5)
    return False


def _demo_credentials(workspace: Workspace) -> dict[str, Any]:
    result = workspace.compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "cat",
        "init",
        "/run/usagegate/demo.json",
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        return {}
    try:
        data = json.loads(result.stdout.decode())
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_secret_from_volume(workspace: Workspace, path: str = "/data/initial-api-key") -> str:
    result = workspace.compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "cat",
        "init",
        path,
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.decode(errors="replace").strip()


def _mask(secret: str) -> str:
    if len(secret) <= 8:
        return "*" * len(secret)
    return secret[:3] + "…" + secret[-3:]


def _transaction(statement: str) -> str:
    # The semicolon is required: after `RETURNING x`, a bare COMMIT is read as a column alias, so
    # psql would exit with the transaction open and everything would be rolled back.
    return (
        "BEGIN; SET LOCAL search_path = usagegate, public; "
        + statement.rstrip().rstrip(";")
        + ";\nCOMMIT;\n"
    )


def _sql(
    workspace: Workspace,
    statement: str,
    *,
    variables: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run SQL as a privileged role against the configured database."""
    env = workspace.env
    mode = workspace.mode
    statement = _transaction(statement)
    if mode != MODE_EXTERNAL and workspace.compose_file.name:
        # Bundled PostgreSQL container is part of compose.yaml.
        try:
            return workspace.compose(
                "exec",
                "-T",
                "db",
                "psql",
                "-q",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                _db_name(workspace),
                "-At",
                *_psql_vars(variables or {}),
                capture=True,
                check=check,
                input_bytes=(statement + "\n").encode(),
            )
        except CliError:
            if mode != MODE_DEMO:
                raise
    dsn = (
        env.get("USAGEGATE_BACKUP_DSN")
        or env.get("USAGEGATE_EXTERNAL_ADMIN_DSN")
        or env.get("USAGEGATE_OWNER_DSN")
        or env.get("USAGEGATE_DATABASE_URL")
    )
    if not dsn:
        raise CliError("no database DSN available for SQL diagnostics")
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "host",
        "-e",
        "USAGEGATE_DSN",
        "postgres:17-alpine",
        "sh",
        "-ec",
        'exec psql "$USAGEGATE_DSN" "$@"',
        "sh",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        *(_psql_vars(variables or {})),
    ]
    return _run(
        command,
        capture=True,
        check=check,
        env={"USAGEGATE_DSN": dsn},
        input_bytes=(statement + "\n").encode(),
    )


def _psql_vars(values: dict[str, str]) -> list[str]:
    result: list[str] = []
    for key, value in values.items():
        result.extend(["-v", f"{key}={value}"])
    return result


def _sql_text(workspace: Workspace, statement: str) -> str:
    result = _sql(workspace, statement)
    lines = [line for line in result.stdout.decode(errors="replace").splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def _watermark(workspace: Workspace) -> dict[str, Any]:
    sql = """SELECT json_build_object(
      'schema_revision', (SELECT version_num FROM usagegate.alembic_version LIMIT 1),
      'orgs', (SELECT count(*) FROM usagegate.orgs),
      'journal_count', (SELECT count(*) FROM usagegate.journal),
      'max_posted_at', (SELECT coalesce(max(posted_at)::text, '') FROM usagegate.journal),
      'postings_nano_sum', (SELECT coalesce(sum(amount_nano), 0)::text FROM usagegate.postings),
      'spent_nano_total', (SELECT coalesce(sum(spent_nano), 0)::text
                           FROM usagegate.budget_counters),
      'reservations', (SELECT count(*) FROM usagegate.reservations)
    )::text"""
    raw = _sql_text(workspace, sql)
    if not raw:
        raise CliError("database watermark query returned no result")
    try:
        data = json.loads(raw.splitlines()[-1])
    except ValueError as error:
        raise CliError(f"invalid database watermark response: {raw[:200]}") from error
    return data if isinstance(data, dict) else {}


def _audit_sql_results(workspace: Workspace) -> dict[str, Any]:
    sql = """SELECT json_build_object(
      'audit_differences', (
        SELECT coalesce(jsonb_agg(jsonb_build_object(
          'org', o.org_id::text, 'check', d.check_name, 'subject', d.subject
        )), '[]'::jsonb)
        FROM usagegate.orgs o
        CROSS JOIN LATERAL usagegate.ug_financial_audit(o.org_id) d
      ),
      'unbalanced_journals', (
        SELECT count(*) FROM (
          SELECT journal_id FROM usagegate.postings
          GROUP BY org_id, journal_id
          HAVING sum(amount_nano) <> 0 OR count(*) < 2
        ) bad
      )
    )::text"""
    raw = _sql_text(workspace, sql)
    try:
        data = json.loads(raw.splitlines()[-1])
    except ValueError as error:
        raise CliError(f"invalid audit response: {raw[:200]}") from error
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------- init


def _choose(title: str, options: list[str], default_index: int = 0) -> int:
    print(f"\n{title}")
    for index, option in enumerate(options):
        marker = "❯" if index == default_index else " "  # noqa: RUF001
        print(f"  {marker} {option}")
    if not sys.stdin.isatty():
        return default_index
    raw = input(f"Select [1-{len(options)}] (default {default_index + 1}): ").strip()
    if not raw:
        return default_index
    try:
        value = int(raw) - 1
    except ValueError:
        return default_index
    return value if 0 <= value < len(options) else default_index


def _prompt_yes_no(title: str, *, default: bool) -> bool:
    if not sys.stdin.isatty():
        return default
    suffix = "[Y/n]" if default else "[y/N]"
    raw = input(f"{title} {suffix} ").strip().lower()
    if not raw:
        return default
    return raw in {"y", "yes", "1", "true"}


def _add_headless_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "first organization (headless setup)",
        "Creates the organization, administrator, project budget and a service API key. "
        "Safe to repeat: existing objects are kept. The administrator password is never "
        "passed as an argument: use --admin-password-file or USAGEGATE_HEADLESS_ADMIN_PASSWORD.",
    )
    group.add_argument("--org-name")
    group.add_argument("--admin-login")
    group.add_argument("--admin-password-file")
    group.add_argument("--project-name")
    group.add_argument("--project-selector", help='JSON tags object, for example \'{"app":"x"}\'')
    group.add_argument("--project-limit-usd", help="project budget, exact decimal USD")
    group.add_argument("--root-limit-usd", help="optional organization budget, decimal USD")
    group.add_argument("--window", choices=("day", "week", "month", "lifetime"))
    group.add_argument("--headless-config", help="JSON file with the same fields (nano-USD)")


def _init_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="usagegate init", add_help=add_help)
    parser.add_argument("--dir", default=argparse.SUPPRESS)
    parser.add_argument("--mode", choices=VALID_MODES)
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--database", choices=("bundled", "external"))
    parser.add_argument("--external-db-url")
    parser.add_argument("--external-listen-url")
    parser.add_argument("--external-owner-dsn")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--project", help="Compose project name (default: usagegate)")
    parser.add_argument("--cpuset", help="pin all containers to these CPUs, for example 0-2")
    parser.add_argument("--image")
    parser.add_argument("--dashboard", dest="dashboard", action="store_true", default=True)
    parser.add_argument("--no-dashboard", dest="dashboard", action="store_false")
    parser.add_argument("--ai-assistant", dest="ai", action="store_true", default=False)
    parser.add_argument("--no-ai-assistant", dest="ai", action="store_false")
    parser.add_argument("--demo-data", dest="demo_data", action="store_true", default=True)
    parser.add_argument("--no-demo-data", dest="demo_data", action="store_false")
    parser.add_argument("--skip-start", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--yes", action="store_true", help="confirm --force without a prompt")
    _add_headless_options(parser)
    return parser


def _headless_requested(args: argparse.Namespace) -> bool:
    return bool(args.org_name or args.headless_config or args.admin_login)


def _admin_password(args: argparse.Namespace) -> str:
    if args.admin_password_file:
        return Path(args.admin_password_file).read_text().strip()
    from_env = os.environ.get("USAGEGATE_HEADLESS_ADMIN_PASSWORD", "")
    if from_env:
        return from_env
    if sys.stdin.isatty():
        return getpass.getpass("Administrator password (at least 14 characters): ")
    raise CliError(
        "the administrator password is required: use --admin-password-file or the "
        "USAGEGATE_HEADLESS_ADMIN_PASSWORD environment variable"
    )


def _headless_values(
    args: argparse.Namespace, existing: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The non-secret settings kept in .env, and the one-shot secret passed to the init job."""
    file_values: dict[str, Any] = {}
    if args.headless_config:
        try:
            loaded = json.loads(Path(args.headless_config).read_text())
        except (OSError, ValueError) as error:
            raise CliError(f"cannot read {args.headless_config}: {error}") from error
        if not isinstance(loaded, dict):
            raise CliError("the headless configuration must be a JSON object")
        file_values = loaded

    def pick(flag: str | None, key: str, env_key: str, default: str = "") -> str:
        if flag:
            return str(flag)
        if key in file_values:
            value = file_values[key]
            return json.dumps(value) if isinstance(value, dict) else str(value)
        return existing.get(env_key) or default

    org_name = pick(args.org_name, "org_name", "USAGEGATE_HEADLESS_ORG_NAME")
    login = pick(args.admin_login, "admin_login", "USAGEGATE_HEADLESS_ADMIN_LOGIN")
    if not org_name or not login:
        raise CliError("headless setup needs --org-name and --admin-login")
    limit = existing.get("USAGEGATE_HEADLESS_PROJECT_LIMIT_NANO", "")
    if args.project_limit_usd:
        limit = str(_usd_to_nano(args.project_limit_usd))
    elif "project_limit_nano" in file_values:
        limit = str(file_values["project_limit_nano"])
    if not limit:
        raise CliError("headless setup needs --project-limit-usd (a hard budget is the point)")
    root = existing.get("USAGEGATE_HEADLESS_ROOT_LIMIT_NANO", "")
    if args.root_limit_usd:
        root = str(_usd_to_nano(args.root_limit_usd))
    elif "root_limit_nano" in file_values:
        root = str(file_values["root_limit_nano"])
    selector = pick(
        args.project_selector, "project_selector", "USAGEGATE_HEADLESS_PROJECT_SELECTOR"
    )
    if selector:
        try:
            parsed = json.loads(selector)
        except ValueError as error:
            raise CliError("--project-selector must be a JSON object of string tags") from error
        if not isinstance(parsed, dict):
            raise CliError("--project-selector must be a JSON object of string tags")
        selector = json.dumps(parsed, separators=(",", ":"), sort_keys=True)
    persistent = {
        "USAGEGATE_HEADLESS_ORG_ID": existing.get("USAGEGATE_HEADLESS_ORG_ID") or str(uuid.uuid4()),
        "USAGEGATE_HEADLESS_ORG_NAME": org_name,
        "USAGEGATE_HEADLESS_ADMIN_LOGIN": login,
        "USAGEGATE_HEADLESS_PROJECT_NAME": pick(
            args.project_name, "project_name", "USAGEGATE_HEADLESS_PROJECT_NAME", "Default project"
        ),
        "USAGEGATE_HEADLESS_PROJECT_SELECTOR": selector,
        "USAGEGATE_HEADLESS_PROJECT_LIMIT_NANO": limit,
        "USAGEGATE_HEADLESS_ROOT_LIMIT_NANO": root,
        "USAGEGATE_HEADLESS_WINDOW": pick(
            args.window, "window", "USAGEGATE_HEADLESS_WINDOW", "month"
        ),
    }
    password = str(file_values.get("admin_password") or "") or _admin_password(args)
    if len(password) < MIN_ADMIN_PASSWORD:
        raise CliError(f"the administrator password needs at least {MIN_ADMIN_PASSWORD} characters")
    return persistent, {"USAGEGATE_HEADLESS_ADMIN_PASSWORD": password}


def _run_headless_init(workspace: Workspace, secret_env: dict[str, str]) -> dict[str, Any]:
    result = workspace.compose(
        "--profile",
        "headless",
        "run",
        "--rm",
        "init",
        capture=True,
        extra_env=secret_env,
    )
    lines = [line for line in result.stdout.decode(errors="replace").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                summary = json.loads(line)
                if isinstance(summary, dict):
                    return summary
    raise CliError("the initialization job printed no summary; inspect `usagegate logs`")


def _print_headless_summary(workspace: Workspace, summary: dict[str, Any]) -> None:
    created = summary.get("created", {})
    made = [name for name, done in sorted(created.items()) if done]
    print(f"✓ First organization ready ({', '.join(made) if made else 'nothing new to create'})")
    print(f"  organization {summary.get('organization_id')} · project {summary.get('project_id')}")
    print(f"  service key id {summary.get('service_key_id')} (the key itself is not shown)")
    print(f"  read it once with: usagegate key --dir {workspace.dir} --output <file>")


def cmd_headless_init(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    if workspace.mode == MODE_DEMO:
        raise CliError("the demo stack creates its own organization")
    persistent, secret_env = _headless_values(args, workspace.env)
    values = {**workspace.env, **persistent}
    _write_env(workspace.env_file, values)
    workspace.env = _load_env(workspace.env_file)
    _print_headless_summary(workspace, _run_headless_init(workspace, secret_env))
    return 0


def cmd_key(args: argparse.Namespace) -> int:
    """Hand over the service key created by headless setup (stdout, or a 0600 file)."""
    workspace = _cmd_dir(args)
    key = _read_secret_from_volume(workspace)
    if not key:
        raise CliError("no service key found; run `usagegate headless-init` first")
    if args.output:
        target = Path(args.output)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(key + "\n")
        print(f"✓ Key written to {target} (mode 0600)")
    else:
        print(key)
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    directory = Path(getattr(args, "dir", None) or str(DEFAULT_DIR)).expanduser().resolve()
    interactive = not args.non_interactive and sys.stdin.isatty() and args.mode is None
    mode = args.mode
    if interactive:
        print("\n  UsageGate\n\n  Control AI spending without a proxy.\n")
        choices = [
            "Local Demo",
            "Self-hosted Single Server",
            "Existing PostgreSQL",
            "Kubernetes (experimental)",
        ]
        picked = _choose("Select deployment mode:", choices, 0)
        mode = (MODE_DEMO, MODE_SINGLE, MODE_EXTERNAL, MODE_KUBERNETES)[picked]
    mode = mode or (MODE_DEMO if not args.external_db_url else MODE_EXTERNAL)
    if args.database == "external" and mode == MODE_SINGLE:
        mode = MODE_EXTERNAL
    if interactive and mode == MODE_SINGLE:
        picked_db = _choose(
            "Select database:",
            ["Create PostgreSQL automatically", "Connect to existing PostgreSQL"],
            0,
        )
        if picked_db == 1:
            mode = MODE_EXTERNAL
    dashboard = args.dashboard
    ai_assistant = args.ai
    demo_data = args.demo_data
    if interactive:
        dashboard = _prompt_yes_no("Enable dashboard?", default=True)
        ai_assistant = _prompt_yes_no(
            "Enable AI assistant? (requires USAGEGATE_PLANNERS wiring after init)",
            default=False,
        )
        if mode == MODE_DEMO:
            demo_data = _prompt_yes_no("Enable demo data?", default=True)
        wants_org = (
            mode in {MODE_SINGLE, MODE_EXTERNAL}
            and not _headless_requested(args)
            and _prompt_yes_no(
                "Create the first organization and administrator now?", default=False
            )
        )
        if wants_org:
            args.org_name = input("Organization name: ").strip()
            args.admin_login = input("Administrator login: ").strip()
            args.project_limit_usd = input("Project budget in USD (for example 100): ").strip()
    if mode == MODE_KUBERNETES:
        return _init_kubernetes(directory, args)
    if _headless_requested(args) and mode == MODE_DEMO:
        raise CliError("the demo stack creates its own organization; use --mode single")
    project_name = args.project or ("usagegate-demo" if mode == MODE_DEMO else "usagegate")
    if not _PROJECT_NAME.match(project_name):
        raise CliError("--project must be lower-case letters, digits, '-' or '_' (at most 40)")
    existing_env = directory.joinpath(".env")
    if existing_env.exists():
        if not args.force:
            raise CliError(
                f"{directory}/.env already exists; pass --force to regenerate (existing secrets "
                "kept unless --force is explicit)"
            )
        _confirm(
            args,
            f"--force replaces every secret in {existing_env}. A database volume created with "
            "the old passwords will refuse the new ones, and API keys hashed with the old "
            "pepper stop working.",
            project_name,
        )
    headless: tuple[dict[str, str], dict[str, str]] | None = None
    if _headless_requested(args):
        headless = _headless_values(args, {})
    source_root = _repo_root()
    template_name = (
        "compose.demo.yaml"
        if mode == MODE_DEMO
        else ("compose.external-db.yaml" if mode == MODE_EXTERNAL else "compose.yaml")
    )
    compose_text = _render_compose(template_name, source_root)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    port = args.port
    if mode == MODE_DEMO and not _free_port(port):
        port = _find_free_port(port)
    project = project_name
    values: dict[str, str] = {
        "USAGEGATE_MODE": mode,
        "USAGEGATE_PROJECT": project,
        "USAGEGATE_PORT": str(port),
        "USAGEGATE_ENV": "production" if mode != MODE_DEMO else "demo",
        "USAGEGATE_IMAGE": args.image or "usagegate:local",
        "USAGEGATE_DASHBOARD": "true" if dashboard else "false",
        "USAGEGATE_DEMO_DATA": "true" if demo_data else "false",
        "USAGEGATE_AI_ASSISTANT": "true" if ai_assistant else "false",
    }
    if args.cpuset:
        values["USAGEGATE_CPUSET"] = args.cpuset
    if headless is not None:
        values.update(headless[0])
    if mode == MODE_SINGLE:
        values.update(
            {
                "POSTGRES_PASSWORD": _new_secret(24),
                "USAGEGATE_OWNER_PASSWORD": _new_secret(24),
                "USAGEGATE_APP_PASSWORD": _new_secret(24),
                "USAGEGATE_API_KEY_PEPPER": _new_secret(32),
                "USAGEGATE_BOOTSTRAP_TOKEN": secrets.token_urlsafe(32),
            }
        )
    elif mode == MODE_EXTERNAL:
        db_url = args.external_db_url or os.environ.get("USAGEGATE_DATABASE_URL", "")
        listen = args.external_listen_url or os.environ.get("USAGEGATE_LISTEN_DATABASE_URL", db_url)
        owner = args.external_owner_dsn or os.environ.get("USAGEGATE_OWNER_DSN", "")
        if not db_url or not listen or not owner:
            raise CliError(
                "Existing PostgreSQL mode requires --external-db-url, --external-listen-url "
                "and --external-owner-dsn (or the corresponding environment variables)"
            )
        values.update(
            {
                "POSTGRES_PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
                "USAGEGATE_OWNER_PASSWORD": os.environ.get("USAGEGATE_OWNER_PASSWORD")
                or _password_from_dsn(owner),
                "USAGEGATE_APP_PASSWORD": os.environ.get("USAGEGATE_APP_PASSWORD")
                or _password_from_dsn(db_url),
                "USAGEGATE_API_KEY_PEPPER": os.environ.get("USAGEGATE_API_KEY_PEPPER")
                or _new_secret(32),
                "USAGEGATE_BOOTSTRAP_TOKEN": os.environ.get("USAGEGATE_BOOTSTRAP_TOKEN")
                or secrets.token_urlsafe(32),
                "USAGEGATE_DATABASE_URL": db_url,
                "USAGEGATE_LISTEN_DATABASE_URL": listen,
                "USAGEGATE_OWNER_DSN": owner,
                "USAGEGATE_EXTERNAL_ADMIN_DSN": os.environ.get("USAGEGATE_EXTERNAL_ADMIN_DSN", ""),
            }
        )
    workspace = Workspace(directory)
    _write_env(directory / ".env", values)
    workspace.compose_file.write_text(compose_text)
    workspace.compose_file.chmod(0o600)
    workspace.env = _load_env(directory / ".env")
    workspace.mode = workspace.env.get("USAGEGATE_MODE", mode)
    workspace.project = workspace.env.get("USAGEGATE_PROJECT", project)
    workspace.port = int(workspace.env.get("USAGEGATE_PORT", str(port)))
    print("✓ Configuration generated")
    print("✓ Secure secrets generated")
    if args.skip_start:
        if headless is not None:
            print(
                "The first organization is created once the stack runs: "
                f"usagegate headless-init --dir {directory} (same options)"
            )
        print(f"Start later with: usagegate up --dir {directory}")
        return 0
    started = _start_workspace(workspace, mode, first_run=True)
    if started == 0 and headless is not None:
        _print_headless_summary(workspace, _run_headless_init(workspace, headless[1]))
    return started


def _init_kubernetes(directory: Path, args: argparse.Namespace) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    values = {
        "image": {"repository": args.image or "usagegate", "tag": "latest"},
        "existingDatabase": {
            "enabled": args.database == "external",
            "dsnSecretName": "usagegate-database",
        },
        "secrets": {"create": False, "existingSecret": "usagegate-secrets"},
        "headlessInit": {"enabled": True},
        "dashboard": {"enabled": args.dashboard},
    }
    values_path = directory / "values.yaml"
    values_path.write_text(json.dumps(values, indent=2) + "\n")
    print(f"✓ Tailored values written to {values_path}")
    print("The Helm chart is experimental. Docker Compose is the supported install.")
    print("Create the secrets, then install or upgrade with Helm:")
    print("  kubectl create namespace usagegate")
    print("  helm upgrade --install usagegate charts/usagegate -n usagegate \\")
    print(f"    -f {values_path}")
    return 0


_NO_IMAGE = (
    "no UsageGate image is published yet, so it must be built from source: "
    "git clone https://github.com/Yazeedx0/usagegate && cd usagegate && "
    "uv run usagegate demo (or pass --image to `usagegate init`)"
)


def _is_running(workspace: Workspace) -> bool:
    result = workspace.compose(
        "ps", "--status", "running", "--quiet", "api", capture=True, check=False
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _start_workspace(workspace: Workspace, mode: str, *, first_run: bool) -> int:
    if _which("docker") is None:
        raise CliError("Docker is required but not installed; install Docker Desktop/Engine first")
    started = time.monotonic()
    image = (
        "usagegate-demo:local"
        if mode == MODE_DEMO
        else workspace.env.get("USAGEGATE_IMAGE", "usagegate:local")
    )
    image_exists = (
        _run(["docker", "image", "inspect", image], capture=True, check=False).returncode == 0
    )
    in_checkout = _repo_root() is not None
    if not in_checkout and not image_exists and image.endswith(":local"):
        raise CliError(_NO_IMAGE)
    # A `:local` image comes from this checkout: rebuild so code changes are not ignored. Docker's
    # layer cache makes an unchanged build cheap.
    build = in_checkout and (image.endswith(":local") or not image_exists)
    up_args = ["up", "-d", "--remove-orphans"]
    if build:
        up_args.append("--build")
    workspace.compose(*up_args)
    ready = _wait_ready(workspace, 240 if mode == MODE_DEMO else 180)
    if not ready:
        logs = workspace.compose("logs", "--tail", "50", capture=True, check=False)
        raise CliError(
            "stack did not become ready; inspect logs with `usagegate logs`:\n"
            + logs.stdout.decode(errors="replace")[-3000:]
        )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    print("✓ Database initialized")
    print("✓ Migrations applied")
    print("✓ Workers started")
    print("✓ Dashboard ready")
    print(f"\nDashboard   {_url(workspace)}")
    if mode == MODE_DEMO:
        creds = _demo_credentials(workspace)
        if creds:
            orgs = creds.get("organizations", [])
            first = orgs[0] if orgs else {}
            print(f"Login       {creds.get('login', 'demo')}")
            if first:
                print(f"Workspace   {first.get('name')} · {first.get('id')}")
            # The demo dataset is synthetic and uses disposable local credentials.
            print(f"Password    {creds.get('password', '')}")
        print(f"First budget enforcement ready in {elapsed_ms} ms")
        print("Try: usagegate demo traffic --requests 1000 --budget 10")
    else:
        if workspace.env.get("USAGEGATE_DASHBOARD", "true").lower() != "false":
            print(
                f"First admin {_url(workspace)}/setup (bootstrap token is in {workspace.env_file})"
            )
        print("Next: usagegate status / doctor / logs")
    if workspace.env.get("USAGEGATE_AI_ASSISTANT", "false").lower() == "true":
        print(
            "AI assistant requested: configure USAGEGATE_PLANNERS as documented in "
            "docs/BACKEND_OPERATIONS.md (no model calls are enabled by default)."
        )
    if first_run:
        print(f"Installed in {workspace.dir} · elapsed {elapsed_ms} ms")
    return 0


# ---------------------------------------------------------------------------- lifecycle


def _cmd_dir(args: argparse.Namespace) -> Workspace:
    workspace = Workspace(Path(args.dir or DEFAULT_DIR))
    workspace.require_configured()
    return workspace


def cmd_up(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    return _start_workspace(workspace, workspace.mode or MODE_SINGLE, first_run=False)


def cmd_down(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    command = ["down", "--remove-orphans"]
    if args.volumes:
        if workspace.mode != MODE_DEMO:
            _confirm(
                args,
                f"This deletes the database and data volumes of project {workspace.project!r}. "
                "Backups in the installation directory are kept.",
                workspace.project,
            )
        command.append("-v")
    workspace.compose(*command)
    print("Stopped UsageGate" + (" and removed volumes" if args.volumes else ""))
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    workspace.compose("restart")
    if not _wait_ready(workspace):
        raise CliError("stack did not become ready after restart")
    print(f"Restarted · {_url(workspace)}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    ps = workspace.compose("ps", capture=True, check=False)
    print(ps.stdout.decode(errors="replace"))
    health: dict[str, str] = {}
    for probe in ("healthz", "readyz"):
        try:
            with urllib.request.urlopen(f"{_url(workspace)}/{probe}", timeout=3) as response:
                health[probe] = response.read().decode()
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            health[probe] = f"unavailable ({error})"
        print(f"{probe}: {health[probe]}")
    image = workspace.env.get("USAGEGATE_IMAGE", "")
    try:
        revision = _current_revision(workspace)
    except CliError:
        revision = "unavailable"
    print(f"image: {image}")
    print(f"schema: {revision}")
    previous = workspace.env.get("USAGEGATE_PREVIOUS_IMAGE")
    if previous:
        print(f"previous image (for rollback): {previous}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    command = ["logs", "--tail", str(args.tail)]
    if args.follow:
        command.append("--follow")
    if args.service:
        command.append(args.service)
    workspace.compose(*command, capture=False)
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    repo = _repo_root()
    print(f"usagegate {_version()}")
    if repo is not None:
        print(f"source checkout {repo}")
    else:
        print("installed package (no source checkout detected)")
    return 0


# ---------------------------------------------------------------------------- doctor


def _check(name: str, status: str, detail: str, hint: str = "") -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def _docker_memory_gb() -> int | None:
    if platform.system() == "Darwin":
        try:
            raw = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()
            return int(raw) // (1024**3)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    if platform.system() != "Linux":
        return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // (1024**2)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _doctor_checks(workspace: Workspace) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    docker = _which("docker")
    if docker is None:
        checks.append(_check("docker", "fail", "docker not found", "Install Docker Engine/Desktop"))
        return checks
    try:
        version = (
            _run(
                ["docker", "version", "--format", "{{.Server.Version}}"], capture=True, check=False
            )
            .stdout.decode()
            .strip()
        )
    except OSError as error:
        checks.append(_check("docker", "fail", str(error), "Start Docker daemon"))
        return checks
    checks.append(
        _check(
            "docker",
            "pass" if version else "fail",
            version or "daemon unreachable",
            "" if version else "Start Docker daemon",
        )
    )
    compose_version = (
        _run(["docker", "compose", "version", "--short"], capture=True, check=False)
        .stdout.decode()
        .strip()
    )
    checks.append(
        _check(
            "compose",
            "pass" if compose_version else "fail",
            compose_version or "compose plugin missing",
            "" if compose_version else "Install docker compose plugin",
        )
    )
    if workspace.env_file.is_file():
        mode = stat.S_IMODE(workspace.env_file.stat().st_mode)
        checks.append(
            _check(
                "config",
                "pass" if mode & 0o077 == 0 else "warn",
                f".env mode {oct(mode)}",
                "" if mode & 0o077 == 0 else f"chmod 600 {workspace.env_file}",
            )
        )
        weak = [
            key
            for key in (
                "POSTGRES_PASSWORD",
                "USAGEGATE_OWNER_PASSWORD",
                "USAGEGATE_APP_PASSWORD",
                "USAGEGATE_API_KEY_PEPPER",
            )
            if key in workspace.env
            and (
                workspace.env[key].strip().lower() in WEAK_SECRETS
                or (len(workspace.env[key].strip()) < 24 and workspace.mode != MODE_DEMO)
            )
        ]
        checks.append(
            _check(
                "secrets",
                "fail" if weak else "pass",
                f"weak secrets: {', '.join(weak)}" if weak else "secret lengths sane",
                "Regenerate with `usagegate init --force --dir ...`" if weak else "",
            )
        )
        if workspace.mode != MODE_DEMO and workspace.compose_file.is_file():
            port = workspace.port
            free = _free_port(port)
            ours = not free and _is_running(workspace)
            checks.append(
                _check(
                    "port",
                    "pass" if free or ours else "warn",
                    f"127.0.0.1:{port} "
                    + (
                        "free"
                        if free
                        else "used by this stack"
                        if ours
                        else "used by another process"
                    ),
                    "Choose a free USAGEGATE_PORT before starting the stack",
                )
            )
    else:
        checks.append(_check("config", "warn", "no .env found", "Run `usagegate init`"))
    usage = shutil.disk_usage(workspace.dir if workspace.dir.exists() else Path.home())
    free_gb = usage.free // (1024**3)
    checks.append(
        _check(
            "disk",
            "pass" if free_gb >= 5 else "warn",
            f"{free_gb} GiB free",
            "Keep at least 5 GiB for images, PostgreSQL WAL and backups",
        )
    )
    mem_gb = _docker_memory_gb()
    checks.append(
        _check(
            "memory",
            "pass" if mem_gb is None or mem_gb >= 2 else "warn",
            f"{mem_gb} GiB host RAM" if mem_gb is not None else "unknown",
            "Demo target is 1 GiB; single-server target 2 GiB",
        )
    )
    if not workspace.env_file.is_file():
        return checks

    # Database diagnostics (bundled or external) through a privileged SQL connection.
    try:
        db_rows = _sql_text(
            workspace,
            "SELECT json_build_object("
            "'version', current_setting('server_version'), "
            "'recovery', pg_is_in_recovery(), "
            "'ssl', coalesce((SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()), false), "
            "'sync_commit', current_setting('synchronous_commit'), "
            "'sync_standby', current_setting('synchronous_standby_names'), "
            "'durability', (SELECT json_build_object('mode', mode, 'strict_ok', strict_ok, "
            "'assumptions', assumptions) FROM usagegate.ug_durability())"
            ")::text",
        )
        info = json.loads(db_rows.splitlines()[-1])
        version = str(info.get("version", ""))
        major = int(version.split(".")[0]) if version.split(".")[0].isdigit() else 0
        checks.append(
            _check(
                "postgresql",
                "pass" if major >= 15 else "fail",
                f"server {version}",
                "" if major >= 15 else "PostgreSQL 15-17 is supported",
            )
        )
        checks.append(
            _check(
                "replication",
                "warn" if info.get("recovery") else "pass",
                f"in_recovery={info.get('recovery')} ssl={info.get('ssl')}",
                "Admission requires a writable primary (S5)" if info.get("recovery") else "",
            )
        )
        durability = info.get("durability") or {}
        strict_ok = bool(durability.get("strict_ok"))
        checks.append(
            _check(
                "durability",
                "pass" if strict_ok else "warn",
                f"mode={durability.get('mode')} strict_ok={strict_ok}",
                ""
                if strict_ok
                else (
                    "For strict budgets use synchronous replication + operator attestations or "
                    "attest single_node/managed_zero_loss (docs/BACKEND_OPERATIONS.md)"
                ),
            )
        )
        schema_rev = _sql_text(workspace, "SELECT version_num FROM usagegate.alembic_version")
        checks.append(
            _check(
                "schema",
                "pass" if schema_rev else "fail",
                f"applied {schema_rev or 'none'}",
                "" if schema_rev else "Run `usagegate up` / migration job",
            )
        )
        beats = _sql_text(
            workspace,
            "SELECT json_build_object("
            "'orgs', (SELECT count(*) FROM usagegate.orgs), "
            "'kinds', coalesce((SELECT json_object_agg(kind, age) FROM ("
            "SELECT kind, round(extract(epoch FROM now() - max(at)))::int AS age "
            "FROM usagegate.worker_heartbeats GROUP BY kind) k), '{}'::json))::text",
        )
        beat = json.loads(beats.splitlines()[-1]) if beats else {}
        kinds = beat.get("kinds") or {}
        if not beat.get("orgs"):
            workers_status, workers_detail, workers_hint = (
                "pass",
                "no organization yet, so workers have nothing to report",
                "",
            )
        elif not kinds:
            workers_status, workers_detail, workers_hint = (
                "warn",
                "no worker heartbeat recorded",
                "Start the worker role and check `usagegate logs worker`",
            )
        else:
            stale = {kind: age for kind, age in kinds.items() if age > WORKER_STALE_SECONDS}
            workers_status = "fail" if stale else "pass"
            workers_detail = ", ".join(f"{kind} {age}s ago" for kind, age in sorted(kinds.items()))
            workers_hint = "A worker stopped reporting; `usagegate logs worker`" if stale else ""
        checks.append(_check("workers", workers_status, workers_detail, workers_hint))
        backlog = _sql_text(
            workspace,
            "SELECT json_build_object("
            "'pending_jobs', (SELECT count(*) FROM usagegate.service_jobs "
            "WHERE status IN ('pending','running')), "
            "'failed_jobs', (SELECT count(*) FROM usagegate.service_jobs WHERE status='failed'), "
            "'unposted_facts', (SELECT count(*) FROM usagegate.event_inbox "
            "WHERE posted_at IS NULL)"
            ")::text",
        )
        queue = json.loads(backlog.splitlines()[-1])
        status = (
            "fail"
            if queue.get("failed_jobs")
            else ("warn" if queue.get("pending_jobs") or queue.get("unposted_facts") else "pass")
        )
        checks.append(_check("backlog", status, json.dumps(queue), "Inspect /v1/records/jobs"))
        skew = _sql_text(
            workspace,
            "SELECT round(extract(epoch FROM (now() - clock_timestamp())))::text",
        )
        try:
            skew_seconds = abs(int(decimal.Decimal(skew)))
        except (ValueError, decimal.InvalidOperation):
            skew_seconds = 0
        checks.append(
            _check(
                "clock",
                "pass" if skew_seconds <= 5 else "fail",
                f"host/db skew {skew_seconds}s",
                "" if skew_seconds <= 5 else "Sync NTP; budget windows use UTC",
            )
        )
    except (CliError, ValueError, KeyError) as error:
        checks.append(
            _check(
                "postgresql",
                "fail",
                str(error)[:300],
                "Start the stack (`usagegate up`) or verify DSNs",
            )
        )
    ready = False
    try:
        with urllib.request.urlopen(f"{_url(workspace)}/readyz", timeout=3) as response:
            ready = response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        ready = False
    checks.append(
        _check(
            "services",
            "pass" if ready else "fail",
            f"{_url(workspace)}/readyz {'ok' if ready else 'unreachable'}",
            "" if ready else "Run `usagegate up` and inspect `usagegate logs`",
        )
    )
    backup_dir = workspace.dir / "backups"
    manifests = sorted(backup_dir.glob("*.json")) if backup_dir.is_dir() else []
    if not manifests:
        checks.append(
            _check(
                "backup",
                "warn",
                "no backup manifest found",
                "Run `usagegate backup --dir ...` and schedule it",
            )
        )
    else:
        latest = max(manifests, key=lambda p: p.stat().st_mtime)
        age_days = int((time.time() - latest.stat().st_mtime) // 86400)
        verified = False
        with contextlib.suppress(OSError, ValueError):
            verified = bool(json.loads(latest.read_text()).get("verified_at"))
        checks.append(
            _check(
                "backup",
                "pass" if age_days <= 7 and verified else "warn",
                f"{latest.name} age {age_days}d verified={verified}",
                "" if age_days <= 7 and verified else "Run `usagegate backup --verify`",
            )
        )
    return checks


def cmd_doctor(args: argparse.Namespace) -> int:
    workspace = Workspace(Path(args.dir or DEFAULT_DIR))
    checks = _doctor_checks(workspace)
    if args.json:
        print(json.dumps({"checks": checks}, indent=2))
    else:
        icons = {"pass": "✓", "warn": "!", "fail": "✗"}
        for item in checks:
            print(f"{icons.get(item['status'], '?')} {item['name']:<12} {item['detail']}")
            if item["hint"] and item["status"] != "pass":
                print(f"    → {item['hint']}")
    failed = [item for item in checks if item["status"] == "fail"]
    warned = [item for item in checks if item["status"] == "warn"]
    if failed or (args.strict and warned):
        return 1
    return 0


# ---------------------------------------------------------------------------- backup


def _backup_dir(workspace: Workspace) -> Path:
    directory = workspace.dir / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    return directory


def _pg_dump_to(workspace: Workspace, handle: IO[bytes]) -> None:
    """Stream a custom-format dump into ``handle`` (never held in memory)."""
    if workspace.mode == MODE_EXTERNAL:
        dsn = workspace.env.get("USAGEGATE_BACKUP_DSN") or workspace.env.get(
            "USAGEGATE_EXTERNAL_ADMIN_DSN"
        )
        if not dsn:
            raise CliError(
                "external PostgreSQL backup requires USAGEGATE_BACKUP_DSN "
                "(privileged read DSN) in .env"
            )
        # -T: without a pseudo-terminal the binary dump is not rewritten by a tty line discipline.
        workspace.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "sh",
            "init",
            "-ec",
            'exec pg_dump -Fc -d "$USAGEGATE_DSN"',
            stdout=handle,
            extra_env={"USAGEGATE_DSN": dsn},
        )
        return
    # Bundled stack: use the PostgreSQL container's own, matching pg_dump.
    workspace.compose(
        "exec",
        "-T",
        "db",
        "pg_dump",
        "-U",
        "postgres",
        "-Fc",
        "-d",
        _db_name(workspace),
        stdout=handle,
    )


def _verify_manifest(manifest_path: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict):
        raise CliError("backup manifest must be a JSON object")
    dump_path = manifest_path.with_suffix(".dump")
    if not dump_path.is_file():
        raise CliError(f"missing backup dump {dump_path}")
    digest = hashlib.sha256(dump_path.read_bytes()).hexdigest()
    if not hmac.compare_digest(digest, str(manifest.get("sha256", ""))):
        raise CliError("backup checksum mismatch")
    if dump_path.stat().st_size != int(manifest.get("bytes", -1)):
        raise CliError("backup byte size mismatch")
    return manifest


def _ephemeral_restore_verify(  # noqa: PLR0911 - explicit verification failures
    dump_path: Path, manifest: dict[str, Any], *, cpuset: str = ""
) -> tuple[bool, str]:
    name = f"usagegate-verify-{secrets.token_hex(4)}"
    password = secrets.token_hex(16)
    started = _run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            *(["--cpuset-cpus", cpuset] if cpuset else []),
            "--name",
            name,
            "-e",
            f"POSTGRES_PASSWORD={password}",
            "postgres:17-alpine",
        ],
        capture=True,
    )
    if started.returncode != 0:
        return False, "docker run failed for verification container"
    try:
        deadline = time.monotonic() + 60
        ready = False
        while time.monotonic() < deadline:
            probe = _run(
                ["docker", "exec", name, "pg_isready", "-U", "postgres"], capture=True, check=False
            )
            if probe.returncode == 0:
                sql_probe = _run(
                    [
                        "docker",
                        "exec",
                        name,
                        "psql",
                        "-q",
                        "-U",
                        "postgres",
                        "-d",
                        "postgres",
                        "-c",
                        "SELECT 1",
                    ],
                    capture=True,
                    check=False,
                )
                if sql_probe.returncode == 0:
                    ready = True
                    break
            time.sleep(0.5)
        if not ready:
            return False, "verification PostgreSQL did not become ready"
        _run(["docker", "cp", str(dump_path), f"{name}:/tmp/backup.dump"], capture=True)
        _run(["docker", "exec", name, "createdb", "-U", "postgres", "verify"], capture=True)
        _run(
            [
                "docker",
                "exec",
                name,
                "psql",
                "-U",
                "postgres",
                "-d",
                "verify",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE ROLE usagegate_owner; CREATE ROLE usagegate_app;",
            ],
            capture=True,
        )
        restore = _run(
            [
                "docker",
                "exec",
                name,
                "pg_restore",
                "-U",
                "postgres",
                "-d",
                "verify",
                "--no-owner",
                "--exit-on-error",
                "/tmp/backup.dump",
            ],
            capture=True,
            check=False,
        )
        if restore.returncode != 0:
            detail = restore.stderr.decode(errors="replace")[-500:]
            return False, f"pg_restore failed: {detail}"
        sql = """BEGIN;
        SELECT set_config('search_path', 'usagegate, public', true);
        SELECT json_build_object(
          'audit_differences', (SELECT count(*) FROM usagegate.orgs o
             CROSS JOIN LATERAL usagegate.ug_financial_audit(o.org_id) d),
          'journal_count', (SELECT count(*) FROM usagegate.journal),
          'spent_nano_total', (SELECT coalesce(sum(spent_nano),0)::text
                               FROM usagegate.budget_counters)
        )::text;
        COMMIT;"""
        query = _run(
            [
                "docker",
                "exec",
                name,
                "psql",
                "-q",
                "-U",
                "postgres",
                "-d",
                "verify",
                "-At",
                "-c",
                sql,
            ],
            capture=True,
        )
        payload = next(
            (line for line in query.stdout.decode().splitlines() if line.strip().startswith("{")),
            "",
        )
        if not payload:
            return False, f"verification audit returned no result: {query.stdout!r}"
        data = json.loads(payload)
        wm = manifest.get("watermark", {})
        if data.get("audit_differences") != 0:
            return False, f"restored backup has {data.get('audit_differences')} audit findings"
        if str(data.get("journal_count")) != str(wm.get("journal_count")) or str(
            data.get("spent_nano_total")
        ) != str(wm.get("spent_nano_total")):
            return False, "restored watermark does not match manifest"
        return True, "checksum + ephemeral restore + financial audit passed"
    finally:
        _run(["docker", "rm", "-f", name], capture=True, check=False)


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _create_backup(
    workspace: Workspace, *, verify: bool = False, keep: int = 14, prefix: str = "usagegate"
) -> Path:
    workspace.require_configured()
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_id = f"{prefix}-{stamp}"
    directory = _backup_dir(workspace)
    dump_path = directory / f"{backup_id}.dump"
    manifest_path = directory / f"{backup_id}.json"
    watermark = _watermark(workspace)
    fd = os.open(dump_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            _pg_dump_to(workspace, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        dump_path.unlink(missing_ok=True)
        raise
    digest, size = _file_digest(dump_path)
    if size == 0:
        dump_path.unlink(missing_ok=True)
        raise CliError("pg_dump returned an empty backup")
    manifest: dict[str, Any] = {
        "format": "usagegate-backup/1",
        "backup_id": backup_id,
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
        "sha256": digest,
        "bytes": size,
        "watermark": watermark,
        "mode": workspace.mode,
        "image": workspace.env.get("USAGEGATE_IMAGE", ""),
        "verified_at": None,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    manifest_path.chmod(0o600)
    if verify:
        ok, detail = _ephemeral_restore_verify(
            dump_path, manifest, cpuset=workspace.env.get("USAGEGATE_CPUSET", "")
        )
        if not ok:
            raise CliError(f"backup verification failed: {detail}")
        manifest["verified_at"] = dt.datetime.now(dt.UTC).isoformat()
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        manifest_path.chmod(0o600)
        print(f"✓ Verified {backup_id}: {detail}")
    manifests = sorted(directory.glob(f"{prefix}-*.json"), key=lambda p: p.stat().st_mtime)
    for old in manifests[:-keep] if keep > 0 else []:
        with contextlib.suppress(OSError):
            old.with_suffix(".dump").unlink()
        with contextlib.suppress(OSError):
            old.unlink()
    return manifest_path


def cmd_backup(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    if args.verify and not args.create:
        targets = (
            [Path(args.verify)]
            if isinstance(args.verify, str)
            else sorted((workspace.dir / "backups").glob("usagegate-*.json"))
        )
        if not targets:
            raise CliError("no backup manifest found to verify")
        for target in targets:
            manifest = _verify_manifest(target)
            ok, detail = _ephemeral_restore_verify(
                target.with_suffix(".dump"),
                manifest,
                cpuset=workspace.env.get("USAGEGATE_CPUSET", ""),
            )
            if not ok:
                raise CliError(f"{target.name}: {detail}")
            manifest["verified_at"] = dt.datetime.now(dt.UTC).isoformat()
            target.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            print(f"✓ {target.name}: {detail}")
        return 0
    manifest_path = _create_backup(workspace, verify=args.verify is True, keep=args.keep)
    manifest = json.loads(manifest_path.read_text())
    print(f"✓ Backup created: {manifest['backup_id']}")
    print(f"  file: {manifest_path.with_suffix('.dump')}")
    print(
        f"  schema: {manifest['watermark'].get('schema_revision')} · "
        f"journals: {manifest['watermark'].get('journal_count')} · "
        f"spent_nano: {manifest['watermark'].get('spent_nano_total')}"
    )
    print(f"  sha256: {manifest['sha256']}")
    return 0


def _restore_dump(workspace: Workspace, dump_path: Path) -> None:
    """Replace the database contents with the dump (streamed through stdin)."""
    with dump_path.open("rb") as handle:
        if workspace.mode == MODE_EXTERNAL:
            dsn = workspace.env.get("USAGEGATE_BACKUP_DSN") or workspace.env.get(
                "USAGEGATE_EXTERNAL_ADMIN_DSN"
            )
            if not dsn:
                raise CliError("external restore requires USAGEGATE_BACKUP_DSN in .env")
            command = [
                "docker",
                "run",
                "--rm",
                *(
                    ["--cpuset-cpus", workspace.env["USAGEGATE_CPUSET"]]
                    if workspace.env.get("USAGEGATE_CPUSET")
                    else []
                ),
                "--network",
                "host",
                "-i",
                "-e",
                "USAGEGATE_DSN",
                "postgres:17-alpine",
                "sh",
                "-ec",
                'pg_restore --clean --if-exists --single-transaction -d "$USAGEGATE_DSN"',
            ]
            result = subprocess.run(
                command,
                stdin=handle,
                capture_output=True,
                check=False,
                env={**os.environ, "USAGEGATE_DSN": dsn},
            )
        else:
            result = subprocess.run(
                [
                    "docker",
                    "compose",
                    "--project-name",
                    workspace.project,
                    "--env-file",
                    str(workspace.env_file),
                    "-f",
                    str(workspace.compose_file),
                    "exec",
                    "-T",
                    "db",
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    _db_name(workspace),
                    "--clean",
                    "--if-exists",
                    "--single-transaction",
                ],
                stdin=handle,
                capture_output=True,
                check=False,
                cwd=str(workspace.dir),
            )
    if result.returncode != 0:
        raise CliError("pg_restore failed: " + result.stderr.decode(errors="replace")[-600:])


def _restore_audit(workspace: Workspace) -> dict[str, Any]:
    return _audit_sql_results(workspace)


def _latest_restore_event(workspace: Workspace) -> dict[str, str] | None:
    sql = """SELECT json_build_object('restore_id', restore_id::text, 'backup_id', backup_id,
      'restored_at', restored_at::text, 'resumed_at', coalesce(resumed_at::text, ''),
      'paused_before', coalesce(ledger_watermark -> 'paused_orgs_before_restore', '[]'::jsonb)
    )::text
      FROM usagegate.restore_events ORDER BY restored_at DESC LIMIT 1"""
    raw = _sql_text(workspace, sql)
    if not raw:
        return None
    data = json.loads(raw.splitlines()[-1])
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else None


def _restore_progress(workspace: Workspace, since: str) -> dict[str, Any]:
    """What reached the restored database after the restore: late facts, orphans, backlog."""
    sql = """SELECT json_build_object(
      'facts_received', (SELECT count(*) FROM event_inbox
                         WHERE received_at >= :'since'::timestamptz),
      'facts_unposted', (SELECT count(*) FROM event_inbox WHERE posted_at IS NULL),
      'facts_quarantined', (SELECT count(*) FROM event_inbox
                            WHERE quarantined_reason IS NOT NULL),
      'orphan_settlements', (SELECT count(*) FROM reservations
                             WHERE 'orphan' = ANY (flags) AND terminal_at >= :'since'::timestamptz)
    )::text"""
    raw = _sql(workspace, sql, variables={"since": since}).stdout.decode().strip().splitlines()
    data = json.loads(raw[-1]) if raw else {}
    return data if isinstance(data, dict) else {}


def cmd_restore(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    if args.resume:
        return _resume_after_restore(workspace, args)
    if args.status:
        event = _latest_restore_event(workspace)
        if event is None:
            raise CliError("no restore event found")
        print(json.dumps({**event, **_restore_progress(workspace, event["restored_at"])}, indent=2))
        return 0
    if not args.backup:
        raise CliError("restore requires a backup manifest path (or --resume / --status)")
    manifest_path = Path(args.backup)
    manifest = _verify_manifest(manifest_path)
    _confirm(
        args,
        f"This replaces the contents of database {_db_name(workspace)!r} (project "
        f"{workspace.project!r}) with backup {manifest.get('backup_id')}. Admissions stay "
        "paused until you resume.",
        workspace.project,
    )
    previous = _watermark(workspace) if not args.skip_preflight else {}
    rewound = False
    try:
        rewound = int(manifest["watermark"].get("journal_count", 0)) < int(
            previous.get("journal_count", 0)
        ) or int(manifest["watermark"].get("spent_nano_total", 0)) < int(
            previous.get("spent_nano_total", 0)
        )
    except (TypeError, ValueError):
        rewound = False
    if rewound and not args.allow_rewind:
        raise CliError(
            "the backup is older than the live database: restoring it rewinds the ledger and "
            "spent totals. Pass --allow-rewind to accept that. Facts that were acknowledged "
            "after the backup are lost with it; unshipped spool facts can still be replayed."
        )
    if not args.skip_safety_backup:
        safety = _create_backup(workspace, keep=0, prefix="prerestore")
        print(f"✓ Safety backup of the current database: {safety.name}")
    paused_before = [
        line
        for line in _sql(
            workspace, "SELECT org_id::text FROM usagegate.orgs WHERE admission_paused"
        )
        .stdout.decode()
        .splitlines()
        if line.strip()
    ]
    print("Stopping serving processes...")
    workspace.compose("stop", "api", "worker", "operations", check=False)
    try:
        print("Restoring dump...")
        _restore_dump(workspace, manifest_path.with_suffix(".dump"))
        print("Applying migrations to the current image head...")
        workspace.compose("run", "--rm", "--no-deps", "migrate")
        # Pause every organization in the same transaction that records the restore; the list of
        # organizations that an operator had paused deliberately is kept to restore on resume.
        restore_id = (
            _sql(
                workspace,
                """UPDATE usagegate.orgs SET admission_paused=true;
            INSERT INTO usagegate.restore_events
              (restore_id, backup_id, source_revision, ledger_watermark,
               previous_ledger_watermark, actor, note)
            VALUES (gen_random_uuid(), :'backup_id', :'source_revision',
              :'watermark'::jsonb, :'previous'::jsonb, :'actor', :'note')
            RETURNING restore_id::text""",
                variables={
                    "backup_id": str(manifest.get("backup_id", "")),
                    "source_revision": str(manifest["watermark"].get("schema_revision", "")),
                    "watermark": json.dumps(
                        {
                            **manifest.get("watermark", {}),
                            "paused_orgs_before_restore": paused_before,
                        }
                    ),
                    "previous": json.dumps(previous),
                    "actor": args.actor or "usagegate-cli",
                    "note": args.note or "operator restore",
                },
            )
            .stdout.decode()
            .strip()
            .splitlines()[-1]
        )
        print(f"Restore recorded {restore_id}; admissions are PAUSED.")
        audit = _restore_audit(workspace)
        report = {
            "restore_id": restore_id,
            "backup_id": manifest.get("backup_id"),
            "rewound": rewound,
            "audit": audit,
        }
        report_path = _backup_dir(workspace) / f"restore-{restore_id}.audit.json"
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        report_path.chmod(0o600)
        differences = audit.get("audit_differences") or []
        unbalanced = int(audit.get("unbalanced_journals") or 0)
        if differences or unbalanced:
            print(
                f"✗ Post-restore audit failed ({len(differences)} diffs, {unbalanced} unbalanced)."
            )
            print(f"  Report: {report_path}")
            print("  Admissions remain paused and the services stay stopped; fix the cause first.")
            return 1
        print("✓ Post-restore financial audit passed (ledger balanced, counters agree).")
        print(f"  Report: {report_path}")
        # Ingestion must be reachable while admissions are paused: client spools that were not
        # shipped before the failure deliver their facts now, and they must be counted before
        # new admissions can spend the same budgets again.
        workspace.compose("up", "-d", "--remove-orphans")
        if not _wait_ready(workspace):
            print("✗ Services did not become ready after the restore; see `usagegate logs`.")
            return 1
        print("✓ Services are up; ingestion is open and every admission is paused.")
        print("  Let client spools deliver, then check: usagegate restore --status")
        print(
            "  Then resume: usagegate restore --resume --actor <name> --note <reason> "
            f"--dir {workspace.dir}"
        )
        return 0
    except Exception:
        print("Restore failed; admissions remain paused/fail-closed. Inspect `usagegate logs`.")
        raise


def _resume_after_restore(workspace: Workspace, args: argparse.Namespace) -> int:
    event = _latest_restore_event(workspace)
    if event is None:
        raise CliError("no restore event found")
    if event["resumed_at"]:
        raise CliError(
            f"restore {event['restore_id']} was already resumed at {event['resumed_at']}"
        )
    if not args.actor:
        raise CliError("--actor is required to resume after restore")
    deadline = time.monotonic() + args.drain_wait
    while True:
        progress = _restore_progress(workspace, event["restored_at"])
        if not progress.get("facts_unposted") or time.monotonic() >= deadline:
            break
        time.sleep(2)
    if progress.get("facts_unposted") and not args.allow_pending_facts:
        raise CliError(
            f"{progress['facts_unposted']} received facts are not posted yet; wait for the worker "
            "(`usagegate logs worker`) or pass --allow-pending-facts"
        )
    audit = _restore_audit(workspace)
    differences = audit.get("audit_differences") or []
    unbalanced = int(audit.get("unbalanced_journals") or 0)
    if differences or unbalanced:
        raise CliError("post-restore audit still fails; refusing to resume admissions")
    note = args.note or "restore audited and resumed"
    try:
        keep_paused = json.loads(event["paused_before"])
    except ValueError:
        keep_paused = []
    _sql(
        workspace,
        """UPDATE usagegate.restore_events
          SET resumed_at=now(), resumed_by=:'actor', resume_note=:'note'
          WHERE restore_id=:'restore_id'::uuid;
          INSERT INTO usagegate.admin_history
            (org_id, resource, target, version, actor, reason, configuration)
          SELECT o.org_id, 'restore', :'restore_id', 1, :'actor', :'note',
                 jsonb_build_object('backup_id', :'backup_id')
          FROM usagegate.orgs o
          ON CONFLICT (org_id, resource, target, version) DO NOTHING;
          UPDATE usagegate.orgs SET admission_paused = (org_id::text = ANY (
              ARRAY(SELECT jsonb_array_elements_text(:'keep'::jsonb))));""",
        variables={
            "actor": args.actor or "usagegate-cli",
            "note": note,
            "restore_id": event["restore_id"],
            "backup_id": event["backup_id"],
            "keep": json.dumps(keep_paused),
        },
    )
    workspace.compose("up", "-d")
    if not _wait_ready(workspace):
        raise CliError("services did not become ready after resume")
    print("✓ Admissions resumed after audited restore; restore event acknowledged in audit trail.")
    print(
        f"  facts received since the restore: {progress.get('facts_received')}, "
        f"orphan settlements: {progress.get('orphan_settlements')}, "
        f"quarantined: {progress.get('facts_quarantined')}"
    )
    if keep_paused:
        print(f"  {len(keep_paused)} organization(s) paused before the restore stay paused.")
    return 0


# ---------------------------------------------------------------------------- upgrade


def _image_head(image: str, cpuset: str = "") -> str:
    """The migration head shipped in an image ('' when the image cannot be inspected)."""
    result = _run(
        [
            "docker",
            "run",
            "--rm",
            *(["--cpuset-cpus", cpuset] if cpuset else []),
            "--entrypoint",
            "python",
            image,
            "-c",
            "from usagegate_server.db.migrate import head_revision; print(head_revision())",
        ],
        capture=True,
        check=False,
    )
    return result.stdout.decode().strip().splitlines()[-1] if result.returncode == 0 else ""


def _set_env(workspace: Workspace, **changes: str) -> None:
    values = {**workspace.env, **changes}
    _write_env(workspace.env_file, values)
    workspace.env = _load_env(workspace.env_file)


def _current_revision(workspace: Workspace) -> str:
    return _sql_text(workspace, "SELECT version_num FROM usagegate.alembic_version")


def cmd_upgrade(args: argparse.Namespace) -> int:
    workspace = _cmd_dir(args)
    doctor = _doctor_checks(workspace)
    failed = [item for item in doctor if item["status"] == "fail"]
    if failed and not args.force:
        raise CliError("pre-flight doctor failed: " + ", ".join(x["name"] for x in failed))
    old_image = workspace.env.get("USAGEGATE_IMAGE", "usagegate:local")
    target_image = args.image or old_image
    cpuset = workspace.env.get("USAGEGATE_CPUSET", "")
    old_revision = _current_revision(workspace)
    backup_path: Path | None = None
    if not args.skip_backup:
        backup_path = _create_backup(workspace, verify=True)
        print(f"✓ Pre-upgrade backup ready: {backup_path.name}")
    if target_image != old_image:
        _set_env(workspace, USAGEGATE_IMAGE=target_image)
    if _repo_root() is not None and target_image.endswith(":local"):
        workspace.compose("build")
    elif not args.skip_pull:
        pulled = workspace.compose("pull", "--quiet", capture=True, check=False)
        local = _run(["docker", "image", "inspect", target_image], capture=True, check=False)
        if pulled.returncode != 0 and local.returncode != 0:
            _set_env(workspace, USAGEGATE_IMAGE=old_image)
            raise CliError(f"cannot pull {target_image} and it is not present locally")
        if pulled.returncode != 0:
            print(f"Note: {target_image} was not pulled; using the local image.")
    target_head = _image_head(target_image, cpuset)
    if not target_head:
        _set_env(workspace, USAGEGATE_IMAGE=old_image)
        raise CliError(
            f"cannot read the migration head of {target_image}; nothing was changed "
            "(is the image present and a UsageGate server image?)"
        )
    print(f"Schema: current {old_revision} -> image head {target_head}")
    # The old processes would keep serving on a schema that the new migrations change under them.
    print("Stopping serving processes for the migration...")
    workspace.compose("stop", "api", "worker", "operations", check=False)
    print("Running standalone migration job...")
    migrate = workspace.compose("run", "--rm", "--no-deps", "migrate", check=False)
    if migrate.returncode != 0:
        _set_env(workspace, USAGEGATE_IMAGE=old_image)
        workspace.compose("up", "-d", "--remove-orphans", check=False)
        raise CliError(
            "migration failed; the previous image was started again. "
            f"Pre-upgrade backup: {backup_path or 'skipped'}. If the migration changed data "
            "and the old image is not ready, restore the backup with `usagegate restore`."
        )
    _set_env(
        workspace,
        USAGEGATE_PREVIOUS_IMAGE=old_image,
        USAGEGATE_PREVIOUS_REVISION=old_revision,
    )
    workspace.compose("up", "-d", "--remove-orphans")
    if not _wait_ready(workspace):
        raise CliError(
            "services did not become ready after upgrade; inspect `usagegate logs`. "
            "Return to the previous image with `usagegate rollback`; it refuses (and changes "
            "nothing) when the schema change cannot be reversed without losing data."
        )
    audit = _audit_sql_results(workspace)
    if audit.get("audit_differences") or int(audit.get("unbalanced_journals") or 0):
        raise CliError("post-upgrade ledger audit failed; inspect before resuming traffic")
    print("✓ Upgrade complete: migrations applied, readyz ok, ledger audit passed.")
    print(
        f"  schema: {_current_revision(workspace)} · previous image kept for `usagegate rollback`"
    )
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    """Return to the previous image. Schema changes are reversed by the migrations' own
    downgrades, which the database refuses when they would discard recorded facts."""
    workspace = _cmd_dir(args)
    current_image = workspace.env.get("USAGEGATE_IMAGE", "")
    target_image = args.image or workspace.env.get("USAGEGATE_PREVIOUS_IMAGE", "")
    if not target_image:
        raise CliError("no previous image is recorded; pass --image")
    cpuset = workspace.env.get("USAGEGATE_CPUSET", "")
    target_head = _image_head(target_image, cpuset)
    if not target_head:
        raise CliError(f"cannot read the migration head of {target_image}; nothing was changed")
    revision = _current_revision(workspace)
    steps = "no schema change" if revision == target_head else f"schema {revision} -> {target_head}"
    _confirm(
        args,
        f"Roll back {current_image} -> {target_image} ({steps}). Serving processes stop while "
        "this runs. Archived requests, client leases and configured failure policies make the "
        "database refuse the downgrade; nothing is dropped in that case.",
        workspace.project,
    )
    if not args.skip_backup:
        print(f"✓ Backup before rollback: {_create_backup(workspace, verify=True).name}")
    workspace.compose("stop", "api", "worker", "operations", check=False)
    if revision != target_head:
        # The downgrade scripts only exist in the newer image, so run them before switching.
        down = workspace.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "python",
            "migrate",
            "-c",
            "import os; from usagegate_server.db.migrate import downgrade; "
            f"downgrade(os.environ['USAGEGATE_OWNER_DSN'], {target_head!r})",
            capture=True,
            check=False,
        )
        if down.returncode != 0:
            workspace.compose("up", "-d", "--remove-orphans", check=False)
            output = (down.stderr or down.stdout or b"").decode(errors="replace").splitlines()
            reason = next((line for line in output if "cannot downgrade" in line), "")
            raise CliError(
                "the database refused the downgrade, so nothing was rolled back and the current "
                "image is running again. Reason: "
                + (reason.strip() or (output[-1].strip() if output else "unknown"))
                + ". Recorded facts cannot be removed; fix forward, or restore a backup with "
                "`usagegate restore` (which loses everything after it)."
            )
        after = _current_revision(workspace)
        if after != target_head:
            raise CliError(
                f"downgrade ended at {after}, expected {target_head}; services stay stopped"
            )
    _set_env(
        workspace,
        USAGEGATE_IMAGE=target_image,
        USAGEGATE_PREVIOUS_IMAGE="",
        USAGEGATE_PREVIOUS_REVISION="",
    )
    workspace.compose("up", "-d", "--remove-orphans")
    if not _wait_ready(workspace):
        raise CliError("services did not become ready on the previous image; see `usagegate logs`")
    audit = _audit_sql_results(workspace)
    if audit.get("audit_differences") or int(audit.get("unbalanced_journals") or 0):
        raise CliError("post-rollback ledger audit failed; inspect before resuming traffic")
    print(f"✓ Rolled back to {target_image}; schema {_current_revision(workspace)}; audit passed.")
    return 0


# ---------------------------------------------------------------------------- demo


def _demo_env(workspace: Workspace) -> dict[str, str]:
    org = os.environ.get("USAGEGATE_DEMO_ORG", "").strip()
    credentials = _demo_credentials(workspace)
    if not org and credentials:
        orgs = credentials.get("organizations", [])
        if orgs and isinstance(orgs[0], dict):
            org = str(orgs[0].get("id", ""))
    return {"USAGEGATE_DEMO_ORG": org} if org else {}


def cmd_demo(args: argparse.Namespace) -> int:
    action = getattr(args, "demo_action", None)
    if action == "traffic":
        args.traffic = True
    elif action not in (None, ""):
        raise CliError(f"unknown demo action {action!r}; try `usagegate demo traffic`")
    directory = (
        Path(getattr(args, "dir", None) or (Path.home() / ".usagegate" / "demo"))
        .expanduser()
        .resolve()
    )
    if args.clean:
        workspace = Workspace(directory)
        if workspace.compose_file.is_file():
            workspace.compose("down", "-v", "--remove-orphans", check=False)
        print("Demo stack stopped and volumes removed.")
        return 0
    if args.traffic:
        directory = (
            Path(getattr(args, "dir", None) or (Path.home() / ".usagegate" / "demo"))
            .expanduser()
            .resolve()
        )
        workspace = Workspace(directory)
        workspace.require_configured()
        return _run_traffic(
            workspace, requests=args.requests, budget=args.budget, bound=args.bound, org=args.org
        )
    if not (directory / ".env").is_file():
        port = getattr(args, "port", None) or DEFAULT_PORT
        init_args = _init_parser().parse_args(
            [
                "--dir",
                str(directory),
                "--mode",
                MODE_DEMO,
                "--non-interactive",
                "--skip-start",
                "--port",
                str(port),
            ]
        )
        cmd_init(init_args)
    workspace = Workspace(directory)
    workspace.require_configured()
    # A demo that is already running owns its port; moving it would break open dashboards.
    if not _free_port(workspace.port) and not _is_running(workspace):
        new_port = _find_free_port(workspace.port + 1)
        values = dict(workspace.env)
        values["USAGEGATE_PORT"] = str(new_port)
        _write_env(workspace.env_file, values)
        workspace = Workspace(directory)
    started = time.monotonic()
    result = _start_workspace(workspace, MODE_DEMO, first_run=False)
    if result != 0:
        return result
    print(f"Time to first budget enforcement ready: {int((time.monotonic() - started) * 1000)} ms")
    if not args.no_open:
        with contextlib.suppress(Exception):
            webbrowser.open(_url(workspace))
    return 0


def _run_traffic(
    workspace: Workspace, *, requests: int, budget: str, bound: str, org: str | None
) -> int:
    command = [
        "docker",
        "compose",
        "--project-name",
        workspace.project,
        "--env-file",
        str(workspace.env_file),
        "-f",
        str(workspace.compose_file),
        "--profile",
        "tools",
        "run",
        "--rm",
        "--no-deps",
        "traffic",
        "python",
        "-m",
        "usagegate_server.demo_traffic",
        "--requests",
        str(requests),
        "--budget",
        budget,
        "--bound-nano",
        bound,
    ]
    if org:
        command.extend(["--org", org])
    env = {"USAGEGATE_DEMO_ORG": org} if org else _demo_env(workspace)
    started = time.monotonic()
    result = _run(command, cwd=workspace.dir, env=env)
    elapsed = int((time.monotonic() - started) * 1000)
    # stdout carries only the JSON result, so `usagegate demo traffic | jq` works.
    print(f"Traffic scenario finished in {elapsed} ms", file=sys.stderr)
    return result.returncode


# ---------------------------------------------------------------------------- parser


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usagegate", description="UsageGate deployment, demo and operations CLI"
    )
    parser.add_argument("--dir", default=None, help="installation directory")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_dir(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--dir", default=argparse.SUPPRESS)

    init_p = sub.add_parser(
        "init",
        help="interactive/non-interactive setup wizard",
        parents=[_init_parser(add_help=False)],
    )
    init_p.set_defaults(handler=cmd_init)

    up = sub.add_parser("up", help="start or update the stack")
    add_dir(up)
    up.set_defaults(handler=cmd_up)
    down = sub.add_parser("down", help="stop the stack")
    down.add_argument("-v", "--volumes", action="store_true", help="also delete the volumes")
    down.add_argument("--yes", action="store_true", help="confirm deleting volumes")
    add_dir(down)
    down.set_defaults(handler=cmd_down)
    restart = sub.add_parser("restart", help="restart services")
    add_dir(restart)
    restart.set_defaults(handler=cmd_restart)
    status = sub.add_parser("status", help="show service health")
    add_dir(status)
    status.set_defaults(handler=cmd_status)
    logs = sub.add_parser("logs", help="show logs")
    logs.add_argument("service", nargs="?")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("--tail", default="200")
    add_dir(logs)
    logs.set_defaults(handler=cmd_logs)
    doctor = sub.add_parser("doctor", help="deep diagnostics")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--strict", action="store_true")
    add_dir(doctor)
    doctor.set_defaults(handler=cmd_doctor)
    backup = sub.add_parser("backup", help="create or verify backups")
    backup.add_argument("--verify", nargs="?", const=True, default=False)
    backup.add_argument("--create", action="store_true")
    backup.add_argument("--keep", type=int, default=14)
    add_dir(backup)
    backup.set_defaults(handler=cmd_backup)
    restore = sub.add_parser("restore", help="restore a backup with fail-closed audit")
    restore.add_argument("backup", nargs="?")
    restore.add_argument("--resume", action="store_true")
    restore.add_argument("--actor", default="")
    restore.add_argument("--note", default="")
    restore.add_argument("--allow-rewind", action="store_true")
    restore.add_argument("--skip-preflight", action="store_true")
    restore.add_argument("--yes", action="store_true", help="confirm replacing the database")
    restore.add_argument("--status", action="store_true", help="show facts received since restore")
    restore.add_argument("--skip-safety-backup", action="store_true")
    restore.add_argument("--drain-wait", type=int, default=60, help="seconds to let facts post")
    restore.add_argument("--allow-pending-facts", action="store_true")
    add_dir(restore)
    restore.set_defaults(handler=cmd_restore)
    upgrade = sub.add_parser("upgrade", help="backup, migrate and roll out a new image")
    upgrade.add_argument("--image")
    upgrade.add_argument("--skip-backup", action="store_true")
    upgrade.add_argument("--skip-pull", action="store_true")
    upgrade.add_argument("--force", action="store_true")
    add_dir(upgrade)
    upgrade.set_defaults(handler=cmd_upgrade)
    rollback = sub.add_parser(
        "rollback", help="return to the previous image (refuses to lose data)"
    )
    rollback.add_argument("--image", help="image to return to (default: the one before upgrade)")
    rollback.add_argument("--skip-backup", action="store_true")
    rollback.add_argument("--yes", action="store_true")
    add_dir(rollback)
    rollback.set_defaults(handler=cmd_rollback)
    headless = sub.add_parser(
        "headless-init", help="create the first organization without the console (repeatable)"
    )
    _add_headless_options(headless)
    add_dir(headless)
    headless.set_defaults(handler=cmd_headless_init)
    key = sub.add_parser("key", help="read the service API key created by headless setup")
    key.add_argument("--output", help="write to a new 0600 file instead of standard output")
    add_dir(key)
    key.set_defaults(handler=cmd_key)
    version = sub.add_parser("version", help="print CLI version")
    add_dir(version)
    version.set_defaults(handler=cmd_version)
    demo = sub.add_parser("demo", help="zero-config local demo")
    demo.add_argument("--dir", default=argparse.SUPPRESS)
    demo.add_argument("--port", type=int, default=argparse.SUPPRESS)
    demo.add_argument("--no-open", action="store_true")
    demo.add_argument("--clean", action="store_true")
    demo.add_argument("--traffic", action="store_true")
    demo.add_argument("demo_action", nargs="?", help="optional action: traffic")
    demo.add_argument("--requests", type=int, default=1000)
    demo.add_argument("--budget", default="10")
    demo.add_argument("--bound", default=str(NANO_USD))
    demo.add_argument("--org")
    demo.set_defaults(handler=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (CliError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
