import asyncio
import contextlib
import os
import time
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from http import HTTPStatus
from typing import Final

from usagegate_server.metrics import CONTENT_TYPE, family, process_families

# Health and counters of one background process, over HTTP on its own event loop: a worker whose
# loop is blocked does not answer. GET /healthz is 503 when no pass succeeded for too long.
#
# Ports inside the container. They differ because the all-in-one role runs both processes.

SETTLEMENT_PORT: Final = 8001
OPERATIONS_PORT: Final = 8002
SETTLEMENT_STALE_S: Final = 120.0
# One operations job may take three minutes (backend/jobs.py), and it is one step of a pass.
OPERATIONS_STALE_S: Final = 600.0
_REQUEST_TIMEOUT_S: Final = 5.0


class Progress:
    """When this worker last finished work for an organization, or found none to do."""

    def __init__(self, worker: str, stale_after_s: float) -> None:
        self._worker = worker
        self._stale_after_s = stale_after_s
        self._passes: Counter[str] = Counter()
        self._items = 0
        self.succeeded()
        self._passes.clear()  # the start is not a pass

    def succeeded(self, items: int = 0) -> None:
        self._passes["ok"] += 1
        self._items += items
        self._clock = time.monotonic()
        self._time = time.time()

    def failed(self) -> None:
        self._passes["failed"] += 1

    def healthy(self) -> bool:
        return time.monotonic() - self._clock <= self._stale_after_s

    def render(self) -> str:
        worker = f'worker="{self._worker}"'
        lines = [
            *process_families(),
            *family(
                "usagegate_worker_progress_timestamp_seconds",
                "gauge",
                "When the last pass succeeded, or when the process started.",
                [f"usagegate_worker_progress_timestamp_seconds{{{worker}}} {self._time:.3f}"],
            ),
            *family(
                "usagegate_worker_passes_total",
                "counter",
                "Passes over one organization since process start.",
                (
                    f'usagegate_worker_passes_total{{{worker},result="{result}"}} '
                    f"{self._passes[result]}"
                    for result in ("ok", "failed")
                ),
            ),
            *family(
                "usagegate_worker_items_total",
                "counter",
                "Records settled, closed or compacted since process start.",
                [f"usagegate_worker_items_total{{{worker}}} {self._items}"],
            ),
        ]
        return "\n".join(lines) + "\n"


@contextlib.asynccontextmanager
async def serve(
    progress: Progress, port: int | None, environ: Mapping[str, str] = os.environ
) -> AsyncIterator[None]:
    """Answer health requests while the body runs. Without a port, nothing listens.

    ``USAGEGATE_HOST`` is the address, as for the API, and ``USAGEGATE_METRICS`` enables /metrics.
    """
    if port is None:
        yield
        return
    host = environ.get("USAGEGATE_HOST", "").strip() or "127.0.0.1"
    metrics = environ.get("USAGEGATE_METRICS", "").strip().lower() in {"1", "true", "yes", "on"}

    def respond(path: str) -> tuple[HTTPStatus, str]:
        if path == "/healthz":
            if progress.healthy():
                return HTTPStatus.OK, "ok\n"
            return HTTPStatus.SERVICE_UNAVAILABLE, "no successful pass for too long\n"
        if path == "/metrics" and metrics:
            return HTTPStatus.OK, progress.render()
        return HTTPStatus.NOT_FOUND, "not found\n"

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # A slow, broken or oversized request (ValueError) only loses its own connection.
        with contextlib.suppress(TimeoutError, ConnectionError, ValueError):
            async with asyncio.timeout(_REQUEST_TIMEOUT_S):
                request = (await reader.readline()).decode("latin-1").split(" ")
                while (await reader.readline()).strip():
                    pass
                status, text = (
                    respond(request[1])
                    if request[0] == "GET" and len(request) > 1
                    else (HTTPStatus.BAD_REQUEST, "bad request\n")
                )
                body = text.encode()
                head = (
                    f"HTTP/1.1 {status.value} {status.phrase}\r\nContent-Type: {CONTENT_TYPE}\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                )
                writer.write(head.encode() + body)
                await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, host, port)
    try:
        yield
    finally:
        server.close()
