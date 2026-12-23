import email.utils
import math
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Final, Protocol

# Retry profiles (SDK_DESIGN §6, decision D9). UsageGate owns retries for guarded calls so that
# every attempt gets its own intent and top-up check (R7). Each profile reproduces the retry
# semantics of one provider SDK release line, derived from that SDK's source:
#
#   openai 3.74.1     openai/_base_client.py  (_should_retry, _http_stop_reason,
#                     _calculate_retry_timeout, _retry_hint), openai/_constants.py
#   anthropic 2.23.0  anthropic/_base_client.py (_should_retry, _should_retry_failure,
#                     _parse_retry_after_header, _calculate_retry_timeout)
#   google-genai 3.12.0  google/genai/_api_client.py (retry_args), tenacity
#                     wait_exponential_jitter. Without HttpRetryOptions the SDK makes exactly
#                     one attempt (experiment X7).
#
# They are verified by differential tests against the real SDKs (tests/test_retry_differential.py).
# Known divergence: the OpenAI SDK additionally rejects some nonstandard spellings of paired
# ``retry-after-ms``/``retry-after`` headers (underscores, non-ASCII digits, RFC 850 dates
# behind a rejected millisecond hint). This profile treats those like their plain-ASCII
# equivalents. Providers do not send such spellings; the differential corpus covers the
# standard forms.
#
# Delays are seconds as floats: they are latency, not money.

INITIAL_RETRY_DELAY: Final = 0.5
MAX_RETRY_DELAY: Final = 8.0
OPENAI_MAX_RETRY_AFTER: Final = 120.0
ANTHROPIC_MAX_SLEEP: Final = 4_294_967.0
STAINLESS_RETRY_STATUSES: Final = frozenset({408, 409, 429})
GENAI_RETRY_STATUSES: Final = (408, 429, 500, 502, 503, 504, 529)
MAX_ATTEMPTS: Final = 1_000
"""Matches the fact schema limit; also caps a user-configured retry budget."""


_SERVER_ERROR: Final = 500
"""Every 5xx is retryable for the Stainless SDKs."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Failure:
    """What a retry decision may look at: never request or response content.

    ``status`` is ``None`` for transport failures (connection errors and timeouts).
    ``headers`` keys are lower case.
    """

    status: int | None
    headers: Mapping[str, str]
    transport: bool
    transient: bool = False
    """An httpx/httpx2 connect error or timeout raised as such (google-genai retries only these)."""


class RetryProfile(Protocol):
    @property
    def name(self) -> str: ...

    def should_retry(self, failure: Failure) -> bool: ...

    def delay(self, retries_taken: int, failure: Failure, sample: float) -> float:
        """Seconds to wait before retry ``retries_taken + 1``; ``sample`` is U[0, 1)."""
        ...


def _float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _http_date_delay(value: str | None, now: Callable[[], float]) -> float | None:
    if value is None:
        return None
    parsed = email.utils.parsedate_tz(value)
    if parsed is None:
        return None
    try:
        return float(email.utils.mktime_tz(parsed) - now())
    except (OverflowError, ValueError, OSError):
        return None


def _backoff(retries_taken: int, sample: float) -> float:
    exponent = min(retries_taken, 1000)
    base = min(INITIAL_RETRY_DELAY * math.pow(2.0, exponent), MAX_RETRY_DELAY)
    return max(base * (1 - 0.25 * sample), 0.0)


@dataclass(frozen=True, slots=True)
class OpenAIStainless:
    """openai-python: honours server delays in (0, 120] s; a longer server delay stops retrying."""

    now: Callable[[], float] = time.time
    name: str = "openai-python>=3.74.1,<4"

    def server_delay(self, headers: Mapping[str, str]) -> float | None:
        for header, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
            value = _float(headers.get(header))
            if value is None:
                continue
            if header == "retry-after-ms" and (not math.isfinite(value) or value < 0):
                continue
            if math.isinf(value):
                return OPENAI_MAX_RETRY_AFTER + 1  # an infinite delay refuses the retry
            return value / divisor
        return _http_date_delay(headers.get("retry-after"), self.now)

    def should_retry(self, failure: Failure) -> bool:
        if failure.status is None:
            return failure.transport and failure.headers.get("x-should-retry") != "false"
        should = failure.headers.get("x-should-retry")
        if should == "false":
            return False
        delay = self.server_delay(failure.headers)
        if delay is not None and math.isfinite(delay) and delay > OPENAI_MAX_RETRY_AFTER:
            return False
        if should == "true":
            return True
        return failure.status in STAINLESS_RETRY_STATUSES or failure.status >= _SERVER_ERROR

    def delay(self, retries_taken: int, failure: Failure, sample: float) -> float:
        server = self.server_delay(failure.headers)
        if server is not None and math.isfinite(server) and 0 < server <= OPENAI_MAX_RETRY_AFTER:
            return server
        return _backoff(retries_taken, sample)


@dataclass(frozen=True, slots=True)
class AnthropicStainless:
    """anthropic-python: ``x-should-retry`` overrides status rules; server delays are uncapped."""

    now: Callable[[], float] = time.time
    name: str = "anthropic-python>=2.23.0,<3"

    def server_delay(self, headers: Mapping[str, str]) -> float | None:
        milliseconds = _float(headers.get("retry-after-ms"))
        if milliseconds is not None:
            return milliseconds / 1000
        seconds = _float(headers.get("retry-after"))
        if seconds is not None:
            return seconds
        return _http_date_delay(headers.get("retry-after"), self.now)

    def should_retry(self, failure: Failure) -> bool:
        should = failure.headers.get("x-should-retry")
        if failure.status is None:
            return failure.transport and should != "false"
        if should == "true":
            return True
        if should == "false":
            return False
        return failure.status in STAINLESS_RETRY_STATUSES or failure.status >= _SERVER_ERROR

    def delay(self, retries_taken: int, failure: Failure, sample: float) -> float:
        server = self.server_delay(failure.headers)
        if server is not None and server > 0:
            return min(server, ANTHROPIC_MAX_SLEEP)
        return _backoff(retries_taken, sample)


@dataclass(frozen=True, slots=True)
class GenaiTenacity:
    """google-genai with explicit ``HttpRetryOptions`` (tenacity ``wait_exponential_jitter``).

    Without retry options the SDK never retries; :data:`NO_RETRY` reproduces that.
    """

    statuses: Collection[int] = GENAI_RETRY_STATUSES
    initial_delay: float = 1.0
    max_delay: float = 60.0
    exp_base: float = 2.0
    jitter: float = 1.0
    name: str = "google-genai>=3.12.0,<4"

    def should_retry(self, failure: Failure) -> bool:
        # _api_client.retry_args: APIError with a listed code, or an httpx/httpx2
        # TimeoutException / ConnectError; read errors after connecting are not retried.
        return failure.transient or failure.status in self.statuses

    def delay(self, retries_taken: int, failure: Failure, sample: float) -> float:
        del failure  # google-genai ignores server delay headers
        try:
            result = self.initial_delay * self.exp_base**retries_taken + self.jitter * sample
        except OverflowError:
            result = self.max_delay
        return max(0.0, min(result, self.max_delay))


@dataclass(frozen=True, slots=True)
class NoRetry:
    """One attempt only (google-genai default, X7; also any custom provider by default)."""

    name: str = "no-retry"

    def should_retry(self, failure: Failure) -> bool:
        del failure
        return False

    def delay(self, retries_taken: int, failure: Failure, sample: float) -> float:
        del retries_taken, failure, sample
        return 0.0


OPENAI: Final = OpenAIStainless()
ANTHROPIC: Final = AnthropicStainless()
NO_RETRY: Final = NoRetry()


def lower_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    return {k.lower(): v for k, v in (headers or {}).items()}


def require_max_retries(value: object) -> int:
    if type(value) is not int or not 0 <= value < MAX_ATTEMPTS:
        raise ValueError(f"max_retries must be an int in [0, {MAX_ATTEMPTS - 1}], got {value!r}")
    return value
