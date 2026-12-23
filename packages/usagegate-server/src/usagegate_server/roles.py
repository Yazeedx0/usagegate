import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from typing import NoReturn
from urllib.parse import urlsplit

from usagegate_server.api import ConfigurationError, app_from_env
from usagegate_server.db.bootstrap import RolePasswords, bootstrap
from usagegate_server.db.migrate import upgrade
from usagegate_server.headless import HeadlessInitError, apply_from_env
from usagegate_server.worker_health import OPERATIONS_PORT, SETTLEMENT_PORT

# Single-image role entrypoint.
#
# USAGEGATE_ROLE selects the role:
#   all-in-one (default)  API + settlement worker + operations worker in one container
#   api / admission / dashboard  API (also serves the built React console and /dashboard)
#   worker                settlement/poster worker
#   operations            alerts, jobs, imports and delivery worker
#   migrate               bootstrap roles (when admin DSN is supplied) + run migrations once
#   init                  idempotent headless initialization from env/config file
#
# Long-running roles use the database migration head as a startup gate (fail closed). SIGTERM and
# SIGINT are forwarded to children in all-in-one mode, with a bounded drain window.


LONG_RUNNING = {"api", "admission", "dashboard", "worker", "operations", "all-in-one"}
VALID_ROLES = LONG_RUNNING | {"migrate", "init"}


def role_from_env() -> str:
    role = os.environ.get("USAGEGATE_ROLE", "all-in-one").strip().lower() or "all-in-one"
    if role not in VALID_ROLES:
        raise SystemExit(f"unknown USAGEGATE_ROLE={role!r}; expected one of {sorted(VALID_ROLES)}")
    return role


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is required for this UsageGate role")
    return value


def migrate() -> int:
    owner_dsn = _require_env("USAGEGATE_OWNER_DSN")
    admin_dsn = os.environ.get("USAGEGATE_ADMIN_DSN", "").strip()
    owner_password = os.environ.get("USAGEGATE_OWNER_PASSWORD", "").strip()
    app_password = os.environ.get("USAGEGATE_APP_PASSWORD", "").strip()
    if admin_dsn and owner_password and app_password:
        database = urlsplit(admin_dsn).path.lstrip("/")
        if not database:
            raise SystemExit("USAGEGATE_ADMIN_DSN must include a database name")
        bootstrap(admin_dsn, database, RolePasswords(owner_password, app_password))
        print("usagegate roles bootstrapped", flush=True)  # noqa: T201
    upgrade(owner_dsn)
    print("usagegate migrations applied", flush=True)  # noqa: T201
    return 0


def _api_command() -> list[str]:
    host = os.environ.get("USAGEGATE_HOST", "0.0.0.0")  # noqa: S104 - container bind
    port = os.environ.get("USAGEGATE_HTTP_PORT", "8000")
    return [
        sys.executable,
        "-m",
        "uvicorn",
        "usagegate_server.api:app_from_env",
        "--factory",
        "--host",
        host,
        "--port",
        port,
        "--proxy-headers",
        "--timeout-graceful-shutdown",
        os.environ.get("USAGEGATE_GRACEFUL_TIMEOUT_S", "20"),
        "--no-access-log",
    ]


def _worker_command() -> list[str]:
    port = str(SETTLEMENT_PORT)
    return [sys.executable, "-m", "usagegate_server.cli", "worker", "--health-port", port]


def _operations_command() -> list[str]:
    return [sys.executable, "-m", "usagegate_server.backend.worker", str(OPERATIONS_PORT)]


def _exec(command: Sequence[str]) -> NoReturn:
    os.execvp(command[0], list(command))  # noqa: S606 - fixed argv, no shell
    raise SystemExit(127)


def _supervise(children: list[tuple[str, list[str]]]) -> int:
    stop = False
    processes: list[tuple[str, subprocess.Popen[bytes]]] = []

    def handle(signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True
        for _name, process in processes:
            if process.poll() is None:
                process.send_signal(signum)

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    exit_code = 0
    try:
        for name, command in children:
            processes.append((name, subprocess.Popen(command)))  # noqa: S603
        timeout = float(os.environ.get("USAGEGATE_GRACEFUL_TIMEOUT_S", "20"))
        while not stop:
            for name, process in processes:
                code = process.poll()
                if code is not None and not stop:
                    print(f"{name} exited with status {code}; stopping stack", flush=True)  # noqa: T201
                    exit_code = code or 1
                    stop = True
                    for _other, sibling in processes:
                        if sibling.poll() is None:
                            sibling.terminate()
                    break
            time.sleep(0.25)
        deadline = time.monotonic() + timeout
        for _name, process in processes:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        return exit_code
    finally:
        for _name, process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def main() -> int:
    role = role_from_env()
    if role == "migrate":
        return migrate()
    if role == "init":
        try:
            summary = apply_from_env(os.environ)
        except HeadlessInitError as error:
            raise SystemExit(f"usagegate init: {error}") from error
        print(json.dumps(summary, sort_keys=True), flush=True)  # noqa: T201
        return 0
    if role in {"api", "admission", "dashboard"}:
        # Preflight schema before binding the listening socket.
        try:
            app_from_env()
        except ConfigurationError as error:
            raise SystemExit(f"usagegate {role}: {error}") from error
        return _exec(_api_command())
    if role == "worker":
        _require_env("USAGEGATE_DATABASE_URL")
        return _exec(_worker_command())
    if role == "operations":
        _require_env("USAGEGATE_DATABASE_URL")
        return _exec(_operations_command())
    return _supervise(
        [
            ("api", _api_command()),
            ("worker", _worker_command()),
            ("operations", _operations_command()),
        ]
    )


if __name__ == "__main__":
    raise SystemExit(main())
