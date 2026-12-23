import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

import psycopg

from usagegate_server.admission import Pool
from usagegate_server.auth import Scope, WebPrincipal
from usagegate_server.backend.models import Identity, Password, User
from usagegate_server.db import access
from usagegate_server.db.management import Connection, ManagementError, tenant
from usagegate_server.db.sessions import password_hash, session_id


@dataclass(frozen=True)
class Access:
    pool: Pool
    org: UUID
    token: str
    csrf: str | None

    @asynccontextmanager
    async def transaction(
        self, *, admin: bool = False, scoped: bool = False
    ) -> AsyncIterator[tuple[Connection, Identity]]:
        try:
            async with tenant(self.pool, self.org) as c:
                user = await access.identify(c, self.org, self.token, self.csrf)
                if (admin and user.role != "admin") or (user.subtree and not scoped):
                    raise ManagementError(403, "Insufficient scope")
                yield c, user
        except psycopg.IntegrityError as exc:
            raise ManagementError(409, "Conflicting change") from exc

    async def principal(self) -> WebPrincipal:
        async with self.transaction(admin=True) as (_, user):
            return WebPrincipal(
                self.org,
                "user:" + user.login,
                frozenset({Scope.ADMIN}),
                None,
                session_id(self.token),
            )

    async def save(self, b: User) -> int:
        async with self.transaction(admin=True):
            pass  # refuse before the slow hash
        salt = secrets.token_bytes(16) if b.password else None
        digest = (
            await asyncio.to_thread(password_hash, b.password.get_secret_value(), salt)
            if b.password and salt
            else None
        )
        async with self.transaction(admin=True) as (c, user):
            if user.login == b.login:
                raise ManagementError(403, "Use password change for your own account")
            return await access.save_user(c, self.org, user.login, b, salt=salt, digest=digest)

    async def password(self, b: Password) -> None:
        async with self.transaction(scoped=True) as (c, user):
            original = await access.salt_for(c, user.login)
        old = await asyncio.to_thread(password_hash, b.current.get_secret_value(), original)
        salt = secrets.token_bytes(16)
        new = await asyncio.to_thread(password_hash, b.replacement.get_secret_value(), salt)
        async with self.transaction(scoped=True) as (c, user):
            await access.reset(c, user, old, salt, new)  # only if ``old`` is still the password
