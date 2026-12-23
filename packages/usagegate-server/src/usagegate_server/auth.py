import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

import psycopg
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool, PoolTimeout

# API-key authentication (ADR-0015, D18). Keys are `ugk_<key_id>_<secret>` with a 256-bit secret;
# the database stores HMAC-SHA256(pepper, secret). The org is derived only from the credential.
#
# Cache bounds (D18): every entry has a hard TTL (default 30 s); revocation/expiry/scope changes
# NOTIFY `usagegate_credentials` and every process evicts on receipt; when the LISTEN
# connection drops, the whole cache is flushed before it is trusted again. Expiry and revocation
# timestamps are re-checked on every request, cached or not.

_log = logging.getLogger("usagegate.auth")

KEY_PREFIX: Final = "ugk_"
NOTIFY_CHANNEL: Final = "usagegate_credentials"
_KEY_PATTERN: Final = re.compile(r"^ugk_(?P<key_id>[a-z0-9]{16,32})_(?P<secret>[A-Za-z0-9_-]{43})$")
_SECRET_BYTES: Final = 32
_LOOKUP: Final = (
    "SELECT org_id, verifier, scopes, node_subtree, expires_at, revoked_at "
    "FROM auth_lookup(%(key_id)s)"
)
_ISSUE: Final = (
    "INSERT INTO api_credentials (org_id, key_id, verifier, scopes, node_subtree, expires_at) "
    "VALUES (%(org)s, %(key_id)s, %(verifier)s, %(scopes)s, %(subtree)s, %(expires)s)"
)
_REVOKE: Final = (
    "UPDATE api_credentials SET revoked_at = now() "
    "WHERE org_id = %(org)s AND key_id = %(key_id)s AND revoked_at IS NULL"
)
_SCOPE: Final = "SELECT set_config('usagegate.org_id', %(org)s, true)"

Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]


class Scope(StrEnum):
    ADMIT = "admit"
    INGEST = "ingest"
    READ = "read"
    ADMIN = "admin"
    BUDGET_ADMIN = "budget_admin"
    CUSTOMER_ADMIN = "customer_admin"
    PRICING_ADMIN = "pricing_admin"
    RECONCILIATION_ADMIN = "reconciliation_admin"
    CREDENTIAL_ADMIN = "credential_admin"
    NOTIFICATION_ADMIN = "notification_admin"
    AGENT_ADMIN = "agent_admin"
    OPERATIONS_ADMIN = "operations_admin"


ISSUED_SCOPES = frozenset(Scope)
"""Every scope accepted by credential issuance and the database constraint."""


class AuthenticationError(Exception):
    """The presented key is malformed, unknown, wrong, expired or revoked (HTTP 401)."""


class AuthorizationError(Exception):
    """The key is valid but lacks the scope for the operation (HTTP 403)."""


@dataclass(frozen=True, slots=True)
class Principal:
    org_id: uuid.UUID
    key_id: str
    scopes: frozenset[Scope]
    subtree: uuid.UUID | None

    def require(self, scope: Scope) -> None:
        if scope not in self.scopes:
            raise AuthorizationError(f"key {self.key_id} lacks scope {scope.value!r}")


@dataclass(frozen=True, slots=True)
class _Entry:
    org_id: uuid.UUID
    verifier: bytes
    scopes: frozenset[Scope]
    subtree: uuid.UUID | None
    expires_at: datetime | None
    revoked_at: datetime | None
    cached_at: float


def verifier(pepper: bytes, secret: str) -> bytes:
    return hmac.new(pepper, secret.encode("ascii"), hashlib.sha256).digest()


@dataclass(frozen=True, slots=True)
class IssuedKey:
    key_id: str
    token: str
    """The full key. Shown once; only its verifier is stored."""


class Authenticator:
    """Verifies API keys with a bounded, notification-invalidated cache."""

    def __init__(
        self,
        pool: Pool,
        pepper: bytes,
        *,
        ttl_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if len(pepper) < _SECRET_BYTES:
            raise ValueError("the pepper must be at least 32 bytes")
        if not 0 < ttl_s <= 30.0:  # noqa: PLR2004 - D18 hard bound
            raise ValueError("ttl_s must be in (0, 30] (D18)")
        self._pool = pool
        self._pepper = pepper
        self._ttl = ttl_s
        self._clock = clock
        self._wall = wall_clock
        self._cache: dict[str, _Entry] = {}
        self._listening = False

    @property
    def listening(self) -> bool:
        return self._listening

    def mint(self) -> tuple[IssuedKey, bytes]:
        key_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(_SECRET_BYTES)
        return IssuedKey(key_id, f"{KEY_PREFIX}{key_id}_{secret}"), verifier(self._pepper, secret)

    def evict(self, key_id: str) -> None:
        self._cache.pop(key_id, None)

    def flush(self) -> None:
        self._cache.clear()

    async def authenticate(self, token: str, scope: Scope | None = None) -> Principal:
        match = _KEY_PATTERN.match(token)
        if match is None:
            raise AuthenticationError("malformed API key")
        key_id, secret = match["key_id"], match["secret"]
        entry = self._cache.get(key_id)
        if entry is None or self._clock() - entry.cached_at >= self._ttl:
            entry = await self._lookup(key_id)
        if not hmac.compare_digest(entry.verifier, verifier(self._pepper, secret)):
            raise AuthenticationError("invalid API key")
        now = self._wall()
        if entry.revoked_at is not None and entry.revoked_at <= now:
            raise AuthenticationError("API key revoked")
        if entry.expires_at is not None and entry.expires_at <= now:
            raise AuthenticationError("API key expired")
        principal = Principal(entry.org_id, key_id, entry.scopes, entry.subtree)
        if scope is not None:
            principal.require(scope)
        return principal

    async def _lookup(self, key_id: str) -> _Entry:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_LOOKUP, {"key_id": key_id})
                row = await cursor.fetchone()
        except (psycopg.Error, PoolTimeout) as error:
            # The caller is not authenticated: driver text may name the host, database or role.
            _log.warning("credential lookup failed: %s", error)
            raise ConnectionError("credential lookup unavailable") from error
        if row is None:
            raise AuthenticationError("unknown API key")
        entry = _Entry(
            org_id=row["org_id"],
            verifier=bytes(row["verifier"]),
            scopes=frozenset(Scope(s) for s in row["scopes"]),
            subtree=row["node_subtree"],
            expires_at=row["expires_at"],
            revoked_at=row["revoked_at"],
            cached_at=self._clock(),
        )
        self._cache[key_id] = entry
        return entry

    async def listen(self, conninfo: str, *, reconnect_delay_s: float = 0.5) -> None:
        """Evict cached credentials on NOTIFY. Runs until cancelled; reconnects forever.

        The cache is flushed whenever the LISTEN connection is (re)established, so a dropped
        connection can never leave stale entries trusted beyond the moment it is noticed, and
        never beyond the TTL.
        """
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
                    await conn.execute(f"LISTEN {NOTIFY_CHANNEL}")
                    self.flush()
                    self._listening = True
                    async for notify in conn.notifies():
                        self.evict(notify.payload)
            except psycopg.Error as error:
                _log.warning("credential listener lost: %s", error)
            finally:
                self._listening = False
                self.flush()
            await asyncio.sleep(reconnect_delay_s)


async def issue_key(
    pool: Pool,
    pepper: bytes,
    org_id: uuid.UUID,
    scopes: frozenset[Scope],
    *,
    subtree: uuid.UUID | None = None,
    expires_at: datetime | None = None,
) -> IssuedKey:
    """Create a credential in ``org_id`` (admin path; the management API is milestone M9)."""
    key_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    params = {
        "org": org_id,
        "key_id": key_id,
        "verifier": verifier(pepper, secret),
        "scopes": sorted(s.value for s in scopes),
        "subtree": subtree,
        "expires": expires_at,
    }
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(_SCOPE, {"org": str(org_id)})
        await conn.execute(_ISSUE, params)
    return IssuedKey(key_id=key_id, token=f"{KEY_PREFIX}{key_id}_{secret}")


async def revoke_key(pool: Pool, org_id: uuid.UUID, key_id: str) -> bool:
    """Revoke a credential; every API process is notified on commit."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(_SCOPE, {"org": str(org_id)})
        cursor = await conn.execute(_REVOKE, {"org": org_id, "key_id": key_id})
        return cursor.rowcount == 1


@dataclass(frozen=True, slots=True)
class WebPrincipal(Principal):
    session_hash: bytes
