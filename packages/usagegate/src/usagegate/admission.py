import asyncio
import contextlib
import logging
import random
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Any, Final

import httpx

from usagegate.errors import AdmissionRejected, IncompatibleServer, UnboundedAdmission
from usagegate_core.admission import (
    AdmissionRequest,
    AdmissionResult,
    BoundQuality,
    Decision,
    MeasuredRequest,
    TopUpRequest,
)
from usagegate_core.bounds import CostEnvelope
from usagegate_core.measurement import MEASUREMENT_VERSION, RequestMeasurement
from usagegate_core.report import REPORT_VERSION

# HTTP client for the admission API (FAILURE_SEMANTICS §3.1). Every request is idempotent:
# a re-send carries the same reservation_id / topup_id, so the server returns the stored
# decision instead of admitting twice (I1). 503, 429 and transport errors are re-sent with the
# SAME identity until ``timeout`` elapses; then the outcome is unknown (AdmissionUnknown) and
# the caller applies the failure policy. Other HTTP errors are definitive (AdmissionRejected).

_RETRY_STATUSES: Final = frozenset({429, 502, 503, 504})
_UNKNOWN_TO_SERVER: Final = frozenset({404, 422})
"""How a server answers a body or a path that it does not know."""
_FIRST_DELAY: Final = 0.05
_MAX_DELAY: Final = 1.0


_log = logging.getLogger("usagegate")


class AdmissionUnknown(Exception):  # noqa: N818 - an outcome, not a programming error
    """The admission API did not answer within the timeout. The request may have committed."""


@dataclass(frozen=True, slots=True)
class AdmissionSettings:
    """Connection settings shared by the sync and async admission clients."""

    server_url: str
    api_key: str
    timeout: float = 10.0
    """Total seconds spent re-sending one admission before its outcome counts as unknown."""
    request_timeout: float = 5.0
    """Per-request HTTP timeout."""

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}


def _reads(headers: Mapping[str, str], contract: str) -> int:
    """The newest version of ``contract`` that the server reads (0: none). It reads older ones
    too. See the ``UsageGate-Contracts`` header."""
    for item in headers.get("usagegate-contracts", "").split(","):
        name, _, version = item.strip().partition("=")
        if name == contract and version.isdecimal():
            return int(version)
    return 0


def reads_reports(headers: Mapping[str, str]) -> bool:
    return _reads(headers, "report") >= REPORT_VERSION


def _admission_body(request: AdmissionRequest | MeasuredRequest, *, rates: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "reservation_id": str(request.reservation_id),
        "logical_call_id": str(request.logical_call_id),
        "tags": dict(request.tags),
        "lease_seconds": request.lease_seconds,
    }
    if isinstance(request, MeasuredRequest):
        first = request.measurements[0]
        body |= {"provider": first.provider, "api": first.api, "model": first.model}
        body["measurements"] = [m.to_json_dict() for m in request.measurements]
        if request.require_verified:
            body["require_verified"] = True
        if rates:
            body["envelope"] = True
    else:
        body |= {"provider": request.provider, "api": request.api, "model": request.model}
        body["bound_nano"] = request.bound_nano
        body["bound_quality"] = request.bound_quality.value
    if request.customer is not None:
        body["customer"] = request.customer
    return body


def _envelope(rates: object) -> tuple[CostEnvelope | None, str | None, int]:
    """Rates for admission from client leases. Unusable ones only mean asking the server again."""
    if not isinstance(rates, Mapping):
        return None, None, 0
    try:
        envelope = CostEnvelope.from_json_dict(rates["envelope"])
        return envelope, str(rates["prices"]), int(rates["envelope_lifetime_ms"])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        _log.warning("the server sent rates that this version cannot use: admission stays online")
        return None, None, 0


def _result(data: Mapping[str, Any]) -> AdmissionResult:
    deadline = data.get("deadline")
    denied = data.get("denied_node")
    bound = data.get("bound_nano")
    envelope, prices, lifetime = _envelope(data.get("rates"))
    return AdmissionResult(
        reservation_id=uuid.UUID(str(data["reservation_id"])),
        decision=Decision(data["decision"]),
        state=str(data["state"]),
        hold_nano=int(data["hold_nano"]),
        deadline=datetime.fromisoformat(deadline) if isinstance(deadline, str) else None,
        denied_node=uuid.UUID(denied) if isinstance(denied, str) else None,
        denied_reason=data.get("denied_reason"),
        replay=bool(data.get("replay", False)),
        bound_nano=None if bound is None else int(bound),
        bound_quality=None if bound is None else BoundQuality(data["bound_quality"]),
        reasons=tuple(str(reason) for reason in data.get("reasons", ())),
        envelope=envelope,
        prices=prices,
        envelope_lifetime_ms=lifetime,
    )


def _rejected(
    response: httpx.Response, *, measured: bool
) -> AdmissionRejected | IncompatibleServer:
    try:
        error = response.json().get("error", {})
        code, message = str(error.get("code", "error")), str(error.get("message", ""))
        reasons = tuple(str(reason) for reason in error.get("reasons", ()))
    except (ValueError, AttributeError, TypeError):
        code, message, reasons = "error", response.reason_phrase, ()
    status = response.status_code
    if measured and status in _UNKNOWN_TO_SERVER:
        outdated = _reads(response.headers, "measurement") < MEASUREMENT_VERSION
        if outdated or code == "unsupported_contract":
            return IncompatibleServer("measurement")
        if code == "unbounded_request":
            return UnboundedAdmission(status, code, message, reasons)
    return AdmissionRejected(status, code, message)


def _delay(attempt: int, response: httpx.Response | None) -> float:
    # Jitter keeps the callers of one hot budget from retrying in lockstep.
    if response is not None:
        hint = response.headers.get("retry-after", "")
        if hint.isdecimal():
            return min(float(hint), _MAX_DELAY) * random.uniform(1, 1.25)  # noqa: S311 - jitter
    return min(_FIRST_DELAY * 2**attempt, _MAX_DELAY) * random.uniform(0.5, 1)  # noqa: S311


class _Calls:
    """The three admission operations as (method, path, body) triples."""

    @staticmethod
    def admit(
        request: AdmissionRequest | MeasuredRequest, *, rates: bool
    ) -> tuple[str, dict[str, Any]]:
        return "/v1/admissions", _admission_body(request, rates=rates)

    @staticmethod
    def quote(measurement: RequestMeasurement) -> tuple[str, dict[str, Any]]:
        return "/v1/quotes", {
            "provider": measurement.provider,
            "api": measurement.api,
            "model": measurement.model,
            "measurement": measurement.to_json_dict(),
        }

    @staticmethod
    def top_up(request: TopUpRequest) -> tuple[str, dict[str, Any]]:
        return (
            f"/v1/admissions/{request.reservation_id}/topups",
            {"topup_id": str(request.topup_id), "amount_nano": request.amount_nano},
        )

    @staticmethod
    def extend(reservation_id: uuid.UUID, seconds: int) -> tuple[str, dict[str, Any]]:
        return f"/v1/admissions/{reservation_id}/extend", {"seconds": seconds}


class AdmissionClient:
    """Synchronous admission client. Thread-safe (``httpx.Client`` is)."""

    def __init__(
        self,
        settings: AdmissionSettings,
        *,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        on_answer: Callable[[Mapping[str, str]], None] = lambda _headers: None,
    ) -> None:
        self.settings = settings
        self._on_answer = on_answer
        self._owned = http is None
        self.http = http or httpx.Client(
            base_url=settings.server_url, timeout=settings.request_timeout
        )
        self._sleep = sleep
        self._clock = clock

    def _post(self, path: str, body: dict[str, Any], *, measured: bool = False) -> Any:
        give_up = self._clock() + self.settings.timeout
        attempt = 0
        while True:
            response: httpx.Response | None = None
            with contextlib.suppress(httpx.TransportError):
                response = self.http.post(path, json=body, headers=self.settings.headers())
            if response is not None:
                if response.status_code == HTTPStatus.OK:
                    self._on_answer(response.headers)
                    return response.json()
                if response.status_code not in _RETRY_STATUSES:
                    raise _rejected(response, measured=measured)
            delay = _delay(attempt, response)
            if self._clock() + delay >= give_up:
                raise AdmissionUnknown(path)
            self._sleep(delay)
            attempt += 1

    def admit(
        self, request: AdmissionRequest | MeasuredRequest, *, rates: bool = False
    ) -> AdmissionResult:
        """``rates``: also ask for what the bound of a measured request is computed from."""
        measured = isinstance(request, MeasuredRequest)
        return _result(self._post(*_Calls.admit(request, rates=rates), measured=measured))

    def quote(self, measurement: RequestMeasurement) -> Mapping[str, Any]:
        """The bound that admission would reserve now for one attempt."""
        answer: Mapping[str, Any] = self._post(*_Calls.quote(measurement), measured=True)
        return answer

    def top_up(self, request: TopUpRequest) -> AdmissionResult:
        return _result(self._post(*_Calls.top_up(request)))

    def extend(self, reservation_id: uuid.UUID, seconds: int) -> AdmissionResult:
        return _result(self._post(*_Calls.extend(reservation_id, seconds)))

    def failure_policy(self, tags: Mapping[str, str]) -> Mapping[str, Any]:
        """The composed failure policy of the budgets these tags select."""
        answer: Mapping[str, Any] = self._post("/v1/failure-policy", {"tags": dict(tags)})
        return answer

    def close(self) -> None:
        if self._owned:
            self.http.close()


class AsyncAdmissionClient:
    """Asynchronous admission client with the same semantics as :class:`AdmissionClient`."""

    def __init__(
        self,
        settings: AdmissionSettings,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_answer: Callable[[Mapping[str, str]], None] = lambda _headers: None,
    ) -> None:
        self.settings = settings
        self._on_answer = on_answer
        self._owned = http is None
        self.http = http or httpx.AsyncClient(
            base_url=settings.server_url, timeout=settings.request_timeout
        )
        self._clock = clock

    async def _post(self, path: str, body: dict[str, Any], *, measured: bool = False) -> Any:
        give_up = self._clock() + self.settings.timeout
        attempt = 0
        while True:
            response: httpx.Response | None = None
            with contextlib.suppress(httpx.TransportError):
                response = await self.http.post(path, json=body, headers=self.settings.headers())
            if response is not None:
                if response.status_code == HTTPStatus.OK:
                    self._on_answer(response.headers)
                    return response.json()
                if response.status_code not in _RETRY_STATUSES:
                    raise _rejected(response, measured=measured)
            delay = _delay(attempt, response)
            if self._clock() + delay >= give_up:
                raise AdmissionUnknown(path)
            await asyncio.sleep(delay)
            attempt += 1

    async def admit(
        self, request: AdmissionRequest | MeasuredRequest, *, rates: bool = False
    ) -> AdmissionResult:
        """``rates``: also ask for what the bound of a measured request is computed from."""
        measured = isinstance(request, MeasuredRequest)
        return _result(await self._post(*_Calls.admit(request, rates=rates), measured=measured))

    async def quote(self, measurement: RequestMeasurement) -> Mapping[str, Any]:
        """The bound that admission would reserve now for one attempt."""
        answer: Mapping[str, Any] = await self._post(*_Calls.quote(measurement), measured=True)
        return answer

    async def top_up(self, request: TopUpRequest) -> AdmissionResult:
        return _result(await self._post(*_Calls.top_up(request)))

    async def extend(self, reservation_id: uuid.UUID, seconds: int) -> AdmissionResult:
        return _result(await self._post(*_Calls.extend(reservation_id, seconds)))

    async def failure_policy(self, tags: Mapping[str, str]) -> Mapping[str, Any]:
        """The composed failure policy of the budgets these tags select."""
        answer: Mapping[str, Any] = await self._post("/v1/failure-policy", {"tags": dict(tags)})
        return answer

    async def aclose(self) -> None:
        if self._owned:
            await self.http.aclose()
