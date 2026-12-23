from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from usagegate.retry import Failure, lower_headers
from usagegate_core.events import AttemptOutcome
from usagegate_core.measurement import is_token
from usagegate_core.nonbillable import NonBillableRegistry

# Per-attempt outcome classification (FAILURE_SEMANTICS §2.5, SDK_DESIGN §7). The rule is
# asymmetric on purpose: an attempt is releasable only on positive evidence that nothing
# billable happened. Every failure that is not positively identified is UNCERTAIN.

_PRE_CONNECT: Final = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout"})
"""httpx/httpx2 exception names raised before any request byte is written."""
_TRANSPORT: Final = frozenset(
    {
        "ConnectError", "ConnectTimeout", "PoolTimeout", "ReadTimeout", "WriteTimeout",
        "ReadError", "WriteError", "RemoteProtocolError", "LocalProtocolError",
        "TimeoutException", "NetworkError", "TransportError", "ProxyError",
        "APIConnectionError", "APITimeoutError",
    }
)  # fmt: skip
_TRANSIENT: Final = frozenset(
    {"ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
     "TimeoutException"}
)  # fmt: skip
"""httpx TimeoutException subclasses and ConnectError (google-genai's retryable transport set)."""
_MAX_CHAIN: Final = 16


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptFailure:
    """Metadata of one failed attempt. Never carries prompt, completion or message text."""

    failure: Failure
    pre_connect: bool
    """Positive evidence that the request never left the process (connect-phase failure)."""
    complete_response: bool
    """The provider returned a complete HTTP error response (status and body)."""
    error_type: str
    request_id: str | None


def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and len(seen) < _MAX_CHAIN and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def _is_httpx(error: BaseException) -> bool:
    return type(error).__module__.split(".")[0] in {"httpx", "httpx2"}


def _headers(response: object) -> Mapping[str, str]:
    headers = getattr(response, "headers", None)
    if headers is None:
        return {}
    try:
        return lower_headers({str(k): str(v) for k, v in headers.items()})
    except (AttributeError, TypeError):
        return {}


def _provider_error_type(error: BaseException) -> str:
    """The provider's machine-readable error type, else the exception class name."""
    kinds: list[object] = []
    body = getattr(error, "body", None)
    if isinstance(body, Mapping):
        nested = body.get("error")
        source = nested if isinstance(nested, Mapping) else body
        kinds = [source.get("type"), source.get("code"), source.get("status")]
    kinds.append(getattr(error, "status", None))  # google-genai APIError: RESOURCE_EXHAUSTED
    # Anything longer than an identifier could quote the request.
    return next((str(kind) for kind in kinds if is_token(kind)), type(error).__name__)


def inspect_exception(error: BaseException) -> AttemptFailure:
    """Classify a provider SDK exception, duck-typed across openai, anthropic and google-genai.

    * a status error (``status_code`` / google-genai ``code``) is a complete response;
    * an httpx/httpx2 connect-phase error anywhere in the cause chain is pre-connect;
    * any other transport error happened after connecting (bytes may have been sent);
    * everything else is an unknown failure: retry profiles treat it as non-retryable and the
      attempt stays uncertain.
    """
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        code = getattr(error, "code", None)
        status = code if isinstance(code, int) and 100 <= code <= 599 else None  # noqa: PLR2004
    response = getattr(error, "response", None)
    headers = _headers(response)
    request_id = getattr(error, "request_id", None)
    if not isinstance(request_id, str):
        request_id = headers.get("x-request-id") or headers.get("request-id")
    chain = _chain(error)
    if status is not None:
        return AttemptFailure(
            failure=Failure(status=status, headers=headers, transport=False),
            pre_connect=False,
            complete_response=True,
            error_type=_provider_error_type(error),
            request_id=request_id,
        )
    pre_connect = any(_is_httpx(e) and type(e).__name__ in _PRE_CONNECT for e in chain)
    transport = pre_connect or any(type(e).__name__ in _TRANSPORT for e in chain)
    transient = _is_httpx(error) and type(error).__name__ in _TRANSIENT
    return AttemptFailure(
        failure=Failure(status=None, headers=headers, transport=transport, transient=transient),
        pre_connect=pre_connect,
        complete_response=False,
        error_type=type(error).__name__,
        request_id=request_id,
    )


def classify(
    failure: AttemptFailure,
    *,
    provider: str,
    api: str,
    registry: NonBillableRegistry,
    at: datetime,
) -> AttemptOutcome:
    """The O5 outcome of a failed attempt (FINANCIAL_INVARIANTS §2.4 closed proof list)."""
    if failure.pre_connect:
        return AttemptOutcome.NOT_DISPATCHED
    status = failure.failure.status
    if (
        failure.complete_response
        and status is not None
        and registry.is_non_billable(provider, api, status, failure.error_type, at=at)
    ):
        return AttemptOutcome.REJECTED_UNBILLED
    return AttemptOutcome.UNCERTAIN
