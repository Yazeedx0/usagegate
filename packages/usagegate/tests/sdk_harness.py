import json
import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pytest

import usagegate
from usagegate.bounds import Bound
from usagegate_core.bounds import (
    BoundQuality,
    UnboundedRequestError,
    builtin_profiles,
    quote_measurement,
)
from usagegate_core.bounds.envelope import worst
from usagegate_core.events import Fact, resolve
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.pricing import CatalogStack, builtin_catalog_for

# In-memory stand-in for the admission API (unit level only: the PostgreSQL admission is
# exercised end to end in test_e2e.py). One counter with a limit; idempotent by id.


@dataclass
class FakeAdmission:
    limit_nano: int = 10**12
    held_nano: int = 0
    deny_all: bool = False
    fail_statuses: list[int] = field(default_factory=list)
    """Statuses returned (in order) before the next request is decided."""
    admissions: dict[str, dict[str, Any]] = field(default_factory=dict)
    topups: dict[str, int] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    old_server: bool = False
    """Answer as a server from before measurements and usage reports."""
    lock: threading.Lock = field(default_factory=threading.Lock)

    def decide(  # noqa: PLR0911 - one answer per kind of request
        self, path: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self.requests.append(path)
            self.bodies.append(body)
            if self.fail_statuses:
                status = self.fail_statuses.pop(0)
                return status, {"error": {"code": "unavailable", "message": "scripted"}}
            deadline = (datetime.now(UTC) + timedelta(seconds=600)).isoformat()
            if path == "/v1/quotes":
                return self._bounded({**body, "measurements": [body["measurement"]]})
            if path == "/v1/admissions":
                rid = body["reservation_id"]
                if rid in self.admissions:
                    return 200, {**self.admissions[rid], "replay": True}
                bounded: dict[str, Any] = {}
                if "measurements" in body:
                    status, bounded = self._bounded(body)
                    if status != HTTPStatus.OK:
                        return status, bounded
                amount = bounded.get("bound_nano") or body["bound_nano"]
                admitted = not self.deny_all and self.held_nano + amount <= self.limit_nano
                if admitted:
                    self.held_nano += amount
                decision = {
                    "reservation_id": rid,
                    "decision": "admitted" if admitted else "denied",
                    "state": "HELD" if admitted else "DENIED",
                    "hold_nano": amount if admitted else 0,
                    "deadline": deadline if admitted else None,
                    "denied_node": None if admitted else str(uuid.uuid4()),
                    "denied_reason": None if admitted else "limit",
                    "replay": False,
                    **bounded,
                }
                self.admissions[rid] = decision
                return 200, decision
            rid = path.split("/")[3]
            current = self.admissions[rid]
            if path.endswith("/topups"):
                amount = body["amount_nano"]
                if body["topup_id"] not in self.topups:
                    if self.held_nano + amount > self.limit_nano or self.deny_all:
                        return 200, {**current, "decision": "denied", "denied_reason": "limit"}
                    self.held_nano += amount
                    self.topups[body["topup_id"]] = amount
                    current["hold_nano"] += amount
                return 200, current
            return 200, {**current, "deadline": deadline}

    def _bounded(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """The server's bound of a measured request, with the prices of this release."""
        if self.old_server:
            return 422, {"detail": [{"type": "extra_forbidden", "loc": ["body", "measurements"]}]}
        total = 0
        qualities: list[BoundQuality] = []
        reasons: list[str] = []
        for item in body["measurements"]:
            measurement = RequestMeasurement.from_json_dict(
                item, provider=body["provider"], api=body["api"], model=body["model"]
            )
            try:
                quote = quote_measurement(
                    measurement,
                    stack=CatalogStack(builtin_catalog_for(body["provider"])),
                    profiles=builtin_profiles(),
                    at=datetime.now(UTC),
                    strict=body.get("require_verified", False),
                )
            except UnboundedRequestError as error:
                refusal = {"code": "unbounded_request", "message": str(error)}
                return 422, {"error": {**refusal, "reasons": list(error.reasons)}}
            total += quote.hold.nanos
            qualities.append(quote.quality)
            reasons += quote.reasons
        rates = {
            "prices": "0.0-test",
            "envelope": quote.envelope.to_json_dict(),
            "envelope_lifetime_ms": 3_600_000,
        }
        return 200, {
            "bound_nano": total,
            "bound_quality": worst(qualities).value,
            "reasons": reasons,
            "rates": rates if body.get("envelope") else None,
        }

    def _headers(self) -> dict[str, str]:
        return {} if self.old_server else {"UsageGate-Contracts": "measurement=1, report=1"}

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            status, body = self.decide(request.url.path, json.loads(request.content or b"{}"))
            return httpx.Response(status, json=body, headers=self._headers())

        return httpx.MockTransport(handler)

    def async_transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            status, body = self.decide(request.url.path, json.loads(await request.aread() or b"{}"))
            return httpx.Response(status, json=body, headers=self._headers())

        return httpx.MockTransport(handler)


def client(tmp: Path, admission: FakeAdmission, **settings: Any) -> usagegate.Client:
    http = httpx.Client(base_url="http://ug", transport=admission.transport())
    return usagegate.Client(
        server_url="http://ug",
        api_key="ugk_test",
        spool_dir=tmp / "spool",
        ship=False,
        http=http,
        **settings,
    )


def async_client(tmp: Path, admission: FakeAdmission, **settings: Any) -> usagegate.AsyncClient:
    http = httpx.AsyncClient(base_url="http://ug", transport=admission.async_transport())
    return usagegate.AsyncClient(
        server_url="http://ug",
        api_key="ugk_test",
        spool_dir=tmp / "spool",
        ship=False,
        http=http,
        **settings,
    )


def spool_facts(directory: Path, *, as_written: bool = False) -> list[Fact]:
    """Every unshipped fact in every spool file of ``directory`` (read-only), as the server
    applies them: with the outcome and usage that a provider report proves."""
    facts: list[Fact] = []
    for path in sorted(directory.glob("*.spool.sqlite3")):
        # sqlite3's own context manager ends the transaction but does not close.
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            for (body,) in db.execute("SELECT body FROM queue ORDER BY seq"):
                fact = Fact.from_json_dict(json.loads(body))
                facts.append(fact if as_written else resolve(fact))
    return facts


def by_kind(facts: list[Fact]) -> list[str]:
    out = []
    for fact in facts:
        label = fact.kind.value
        if fact.outcome is not None:
            label += f":{fact.outcome.value}"
        out.append(label)
    return out


def manual(nano: int = 1_000_000, provider: str = "openai", api: str = "chat.completions") -> Bound:
    return Bound.manual(nano=nano, provider=provider, api=api, model="gpt-4o-mini")


def no_sleep() -> Callable[[float], None]:
    def sleep(seconds: float) -> None:
        del seconds

    return sleep


# Fixtures (imported by the test modules: a second conftest.py would clash with the server's).


@pytest.fixture(name="admission")
def admission_fixture() -> FakeAdmission:
    return FakeAdmission()


@pytest.fixture(scope="session", name="anyio_backend")
def anyio_backend_fixture() -> str:
    return "asyncio"
