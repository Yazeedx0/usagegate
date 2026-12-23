import logging
import threading
from collections.abc import Callable, Iterable
from typing import Any, Final
from urllib.parse import urlsplit

from usagegate.reservation import GUARDED
from usagegate_core.capabilities import builtin_capabilities

# Optional transport observer (SDK_DESIGN §2). Attach its hooks to the HTTP client of a
# provider SDK; any request to a known provider host made outside a guarded attempt is
# reported as ``unmetered_call_detected``. It never blocks, alters or delays a request:
# enforcement happens in guarded calls, detection here.

NATIVE_HOSTS: Final = frozenset(
    {"api.openai.com", "api.anthropic.com", "generativelanguage.googleapis.com"}
)
_log = logging.getLogger("usagegate")


def registry_hosts() -> frozenset[str]:
    hosts = set(NATIVE_HOSTS)
    for capability in builtin_capabilities():
        if capability.base_url:
            host = urlsplit(capability.base_url).hostname
            if host and "$" not in host and host not in {"localhost", "127.0.0.1"}:
                hosts.add(host)
    return frozenset(hosts)


class UnmeteredCallObserver:
    """Counts and reports provider requests that bypass UsageGate.

    ``httpx.Client(event_hooks=observer.event_hooks())`` (or the ``httpx2`` equivalent used by
    the OpenAI and Anthropic SDKs) wires it in. ``on_unmetered`` receives the method and host
    only: never paths, headers or bodies.
    """

    def __init__(
        self,
        *,
        hosts: Iterable[str] | None = None,
        on_unmetered: Callable[[str, str], None] | None = None,
    ) -> None:
        self.hosts = frozenset(hosts) if hosts is not None else registry_hosts()
        self.on_unmetered = on_unmetered
        self._lock = threading.Lock()
        self.unmetered = 0

    def observe(self, method: str, url: object) -> bool:
        """Record one outgoing request; True if it was unmetered."""
        host = urlsplit(str(url)).hostname or ""
        if GUARDED.get() or host not in self.hosts:
            return False
        with self._lock:
            self.unmetered += 1
        _log.warning("unmetered_call_detected method=%s host=%s", method, host)
        if self.on_unmetered is not None:
            self.on_unmetered(method, host)
        return True

    def _on_request(self, request: Any) -> None:
        self.observe(str(request.method), request.url)

    async def _on_request_async(self, request: Any) -> None:
        self.observe(str(request.method), request.url)

    def event_hooks(self) -> dict[str, list[Callable[[Any], None]]]:
        return {"request": [self._on_request]}

    def async_event_hooks(self) -> dict[str, list[Callable[[Any], Any]]]:
        return {"request": [self._on_request_async]}
