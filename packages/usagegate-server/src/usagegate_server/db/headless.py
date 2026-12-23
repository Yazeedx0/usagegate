import json
import os
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from usagegate_server.auth import KEY_PREFIX, Scope, verifier
from usagegate_server.db.sessions import password_hash

# Declarative, idempotent headless initialization (database unit of work).
#
# Creates (only when absent) an organization, first administrator, budget root/project and an
# optional service API key. It never logs or returns the plaintext API key or administrator
# password; the key is written atomically with mode 0600 to a caller-provided file/secret mount.


MAX_LIMIT_NANO = 10**18
MAX_NAME_LENGTH = 256
MAX_LOGIN_LENGTH = 128
MIN_PASSWORD_LENGTH = 14
MAX_PASSWORD_LENGTH = 512
MIN_KEY_ID_LENGTH = 16
DEFAULT_SCOPES = ("admit", "ingest", "read")
_NAMESPACE = uuid.UUID("e9b56c1e-4e48-4b5c-9d8d-3f2bd4b8a001")


class HeadlessInitError(ValueError):
    """Invalid or unsafe headless initialization configuration."""


@dataclass(frozen=True, slots=True)
class HeadlessConfig:
    org_id: uuid.UUID
    org_name: str
    admin_login: str
    admin_password: str
    project_id: uuid.UUID
    project_name: str
    project_selector: dict[str, str]
    project_limit_nano: int
    root_limit_nano: int | None = None
    window: str = "month"
    timezone: str = "UTC"
    service_key_file: Path | None = None
    service_key_scopes: tuple[str, ...] = DEFAULT_SCOPES
    service_key_subtree: uuid.UUID | None = None
    pepper: bytes | None = None

    @classmethod
    def from_env(  # noqa: PLR0912, PLR0915 - declarative config parsing
        cls, environ: dict[str, str] | os._Environ[str]
    ) -> "HeadlessConfig":
        raw_config = environ.get("USAGEGATE_HEADLESS_CONFIG", "").strip()
        file_data: dict[str, Any] = {}
        if raw_config:
            path = Path(raw_config)
            try:
                loaded = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError) as error:
                raise HeadlessInitError(f"cannot read headless config {path}: {error}") from error
            if not isinstance(loaded, dict):
                raise HeadlessInitError("headless config must be a JSON object")
            file_data = loaded

        def value(key: str, default: Any = None) -> Any:
            env_key = f"USAGEGATE_HEADLESS_{key.upper()}"
            if env_key in environ and environ[env_key] != "":
                return environ[env_key]
            return file_data.get(key, default)

        def integer(key: str, default: int | None = None) -> int | None:
            raw = value(key, default)
            if raw is None:
                return None
            if isinstance(raw, bool) or not isinstance(raw, int | str):
                raise HeadlessInitError(f"{key} must be an integer nano-USD amount")
            try:
                parsed = int(raw)
            except ValueError as error:
                raise HeadlessInitError(f"{key} must be an integer nano-USD amount") from error
            if not 0 <= parsed <= MAX_LIMIT_NANO:
                raise HeadlessInitError(f"{key} must be between 0 and {MAX_LIMIT_NANO} nano-USD")
            return parsed

        org_raw = str(value("org_id") or "").strip()
        if not org_raw:
            raise HeadlessInitError("USAGEGATE_HEADLESS_ORG_ID is required")
        try:
            org_id = uuid.UUID(org_raw)
        except ValueError as error:
            raise HeadlessInitError("USAGEGATE_HEADLESS_ORG_ID must be a UUID") from error
        org_name = str(value("org_name") or "").strip()
        if not 1 <= len(org_name) <= MAX_NAME_LENGTH:
            raise HeadlessInitError("USAGEGATE_HEADLESS_ORG_NAME is required (1-256 chars)")
        login = str(value("admin_login") or "").strip()
        password = str(value("admin_password") or "")
        if (
            not 1 <= len(login) <= MAX_LOGIN_LENGTH
            or not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH
        ):
            raise HeadlessInitError(
                "USAGEGATE_HEADLESS_ADMIN_LOGIN and a password of at least 14 characters required"
            )
        project_raw = str(value("project_id") or "").strip()
        if not project_raw:
            project_id = uuid.uuid5(_NAMESPACE, f"{org_id}:default-project")
        else:
            try:
                project_id = uuid.UUID(project_raw)
            except ValueError as error:
                raise HeadlessInitError("USAGEGATE_HEADLESS_PROJECT_ID must be a UUID") from error
        project_name = str(value("project_name") or "Default project").strip()
        if not 1 <= len(project_name) <= MAX_NAME_LENGTH:
            raise HeadlessInitError("project_name must be 1-256 characters")
        selector_raw = value("project_selector", {"project": str(project_id)})
        if isinstance(selector_raw, str):
            try:
                selector_raw = json.loads(selector_raw)
            except json.JSONDecodeError as error:
                raise HeadlessInitError("project_selector must be JSON object text") from error
        if not isinstance(selector_raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in selector_raw.items()
        ):
            raise HeadlessInitError("project_selector must be an object of string tags")
        selector = {str(k): str(v) for k, v in selector_raw.items()}
        if "customer" in selector and selector["customer"] == "*":
            raise HeadlessInitError("project selector may not use the reserved customer wildcard")
        limit = integer("project_limit_nano")
        if limit is None:
            raise HeadlessInitError("USAGEGATE_HEADLESS_PROJECT_LIMIT_NANO is required")
        window = str(value("window") or "month")
        if window not in {"day", "week", "month", "lifetime"}:
            raise HeadlessInitError("window must be day, week, month or lifetime")
        key_file_raw = value("service_key_file")
        key_file = Path(str(key_file_raw)).expanduser() if key_file_raw else None
        scopes_raw = value("service_key_scopes", list(DEFAULT_SCOPES))
        if isinstance(scopes_raw, str):
            scopes = tuple(item.strip() for item in scopes_raw.split(",") if item.strip())
        elif isinstance(scopes_raw, list):
            scopes = tuple(str(item) for item in scopes_raw)
        else:
            raise HeadlessInitError("service_key_scopes must be a list or comma-separated string")
        valid_scopes = {scope.value for scope in Scope}
        if not scopes or any(scope not in valid_scopes for scope in scopes):
            raise HeadlessInitError(
                f"service_key_scopes must be chosen from {sorted(valid_scopes)}"
            )
        subtree_raw = value("service_key_subtree")
        subtree = uuid.UUID(str(subtree_raw)) if subtree_raw else None
        pepper_raw = os.environ.get("USAGEGATE_API_KEY_PEPPER", "").strip()
        pepper: bytes | None = None
        if pepper_raw:
            try:
                pepper = bytes.fromhex(pepper_raw)
            except ValueError as error:
                raise HeadlessInitError("USAGEGATE_API_KEY_PEPPER must be hex") from error
        return cls(
            org_id=org_id,
            org_name=org_name,
            admin_login=login,
            admin_password=password,
            project_id=project_id,
            project_name=project_name,
            project_selector=selector,
            project_limit_nano=limit,
            root_limit_nano=integer("root_limit_nano"),
            window=window,
            timezone=str(value("timezone") or "UTC"),
            service_key_file=key_file,
            service_key_scopes=scopes,
            service_key_subtree=subtree,
            pepper=pepper,
        )


def _write_secret(path: Path, value: str) -> None:
    """Atomically create a 0600 secret file; refuse to overwrite an existing non-empty file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, value.encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    temp.replace(path)
    path.chmod(0o600)


def _key_id_from_token(token: str) -> str | None:
    if not token.startswith(KEY_PREFIX):
        return None
    rest = token[len(KEY_PREFIX) :]
    if "_" not in rest:
        return None
    key_id, _secret = rest.split("_", 1)
    return key_id if len(key_id) >= MIN_KEY_ID_LENGTH else None


def initialize(  # noqa: PLR0912, PLR0915 - one transaction, explicit steps
    owner_dsn: str, config: HeadlessConfig
) -> dict[str, Any]:
    """Apply declaratively; rerunning with the same inputs is a no-op."""
    summary: dict[str, Any] = {
        "organization_id": str(config.org_id),
        "project_id": str(config.project_id),
        "created": {},
        "existing": {},
    }
    root_id = uuid.uuid5(_NAMESPACE, f"{config.org_id}:root-budget")
    with psycopg.connect(owner_dsn, row_factory=psycopg.rows.dict_row) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(config.org_id),))
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(config.org_id),)
            )
            org = conn.execute(
                "SELECT name FROM orgs WHERE org_id = %s", (config.org_id,)
            ).fetchone()
            if org is None:
                conn.execute(
                    "INSERT INTO orgs(org_id, name) VALUES (%s, %s)",
                    (config.org_id, config.org_name),
                )
                summary["created"]["organization"] = True
            else:
                # Keep an existing organization name; never overwrite silently.
                summary["existing"]["organization"] = True
            users = conn.execute(
                "SELECT login, role FROM console_users WHERE org_id = %s AND login = %s",
                (config.org_id, config.admin_login),
            ).fetchone()
            if users is None:
                salt = secrets.token_bytes(16)
                digest = password_hash(config.admin_password, salt)
                conn.execute(
                    """INSERT INTO console_users(org_id, login, salt, digest, role)
                    VALUES (%s, %s, %s, %s, 'admin')""",
                    (config.org_id, config.admin_login, salt, digest),
                )
                conn.execute(
                    """INSERT INTO admin_history(org_id, actor, resource, target, version,
                    reason, configuration) VALUES (%s, 'headless-init', 'user', %s, 1,
                    'Initial administrator', '{"role":"admin"}')""",
                    (config.org_id, config.admin_login),
                )
                summary["created"]["administrator"] = True
            else:
                summary["existing"]["administrator"] = True

            def ensure_node(
                node_id: uuid.UUID,
                parent: uuid.UUID | None,
                name: str,
                selector: dict[str, str],
                limit: int,
            ) -> bool:
                found = conn.execute(
                    "SELECT 1 FROM budget_nodes WHERE org_id = %s AND node_id = %s LIMIT 1",
                    (config.org_id, node_id),
                ).fetchone()
                if found is not None:
                    return False
                conn.execute(
                    "SELECT ug_create_node(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        config.org_id,
                        node_id,
                        parent,
                        name,
                        Jsonb(selector),
                        limit,
                        config.window,
                        config.timezone,
                        None,
                        None,
                        False,
                    ),
                )
                conn.execute(
                    """INSERT INTO admin_history(org_id, actor, resource, target, version,
                    reason, configuration) VALUES (%s, 'headless-init', 'budget', %s, 1,
                    'Initial budget', %s)""",
                    (
                        config.org_id,
                        str(node_id),
                        Jsonb({"name": name, "selector": selector, "limit_nano": limit}),
                    ),
                )
                return True

            parent = None
            if config.root_limit_nano is not None:
                parent = root_id
                if ensure_node(
                    root_id, None, f"{config.org_name} root", {}, config.root_limit_nano
                ):
                    summary["created"]["root_budget"] = True
                else:
                    summary["existing"]["root_budget"] = True
            if ensure_node(
                config.project_id,
                parent,
                config.project_name,
                config.project_selector,
                config.project_limit_nano,
            ):
                summary["created"]["project_budget"] = True
            else:
                summary["existing"]["project_budget"] = True

            key_id: str | None = None
            token_path = config.service_key_file
            existing_token = ""
            if token_path is not None and token_path.is_file():
                existing_token = token_path.read_text().strip()
            if existing_token:
                candidate = _key_id_from_token(existing_token)
                active = None
                if candidate is not None:
                    active = conn.execute(
                        """SELECT key_id FROM api_credentials WHERE org_id=%s AND key_id=%s
                        AND revoked_at IS NULL LIMIT 1""",
                        (config.org_id, candidate),
                    ).fetchone()
                if active is not None:
                    key_id = candidate
                    summary["existing"]["service_key"] = True
                else:
                    summary["existing"]["service_key_stale"] = True
            if key_id is None:
                if token_path is None:
                    summary["existing"]["service_key_skipped"] = True
                else:
                    if config.pepper is None:
                        raise HeadlessInitError(
                            "USAGEGATE_API_KEY_PEPPER is required to issue a service key"
                        )
                    key_id = secrets.token_hex(8)
                    secret = secrets.token_urlsafe(32)
                    token = f"{KEY_PREFIX}{key_id}_{secret}"
                    conn.execute(
                        """INSERT INTO api_credentials
                        (org_id, key_id, verifier, scopes, node_subtree)
                        VALUES (%s, %s, %s, %s, %s)""",
                        (
                            config.org_id,
                            key_id,
                            verifier(config.pepper, secret),
                            list(config.service_key_scopes),
                            config.service_key_subtree,
                        ),
                    )
                    _write_secret(token_path, token)
                    summary["created"]["service_key"] = True
            if key_id is not None:
                summary["service_key_id"] = key_id
                if token_path is not None:
                    summary["service_key_file"] = str(token_path)
        return summary


def apply_from_env(environ: dict[str, str] | os._Environ[str]) -> dict[str, Any]:
    owner_dsn = environ.get("USAGEGATE_OWNER_DSN", "").strip()
    if not owner_dsn:
        raise HeadlessInitError("USAGEGATE_OWNER_DSN is required for headless initialization")
    return initialize(owner_dsn, HeadlessConfig.from_env(environ))


__all__ = [
    "DEFAULT_SCOPES",
    "HeadlessConfig",
    "HeadlessInitError",
    "apply_from_env",
    "initialize",
]
