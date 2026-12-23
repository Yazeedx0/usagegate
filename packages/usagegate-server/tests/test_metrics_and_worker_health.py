import asyncio
import contextlib
import socket
import time
from collections.abc import Callable
from typing import Any

import httpx
import psycopg
import pytest

from usagegate_server import worker as settlement
from usagegate_server.admission import AdmissionStore
from usagegate_server.metrics import ApiMetrics
from usagegate_server.worker_health import Progress, serve

pytestmark = pytest.mark.anyio


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def sample(text: str, series: str) -> float:
    return next(float(x.rsplit(" ", 1)[1]) for x in text.splitlines() if x.startswith(series + " "))


async def wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


async def test_health_follows_successful_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.monotonic()
    progress = Progress("settlement", 60)
    port = free_port()
    environ = {"USAGEGATE_METRICS": "true"}
    async with serve(progress, port, environ), httpx.AsyncClient(trust_env=False) as http:
        url = f"http://127.0.0.1:{port}"
        assert (await http.get(url + "/healthz")).status_code == 200
        monkeypatch.setattr("usagegate_server.worker_health.time.monotonic", lambda: now + 120)
        progress.failed()
        assert (await http.get(url + "/healthz")).status_code == 503
        progress.succeeded(3)
        assert (await http.get(url + "/healthz")).status_code == 200
        text = (await http.get(url + "/metrics")).text
        assert (await http.get(url + "/other")).status_code == 404
        assert (await http.post(url + "/healthz")).status_code == 400
    assert sample(text, 'usagegate_worker_passes_total{worker="settlement",result="ok"}') == 1
    assert sample(text, 'usagegate_worker_passes_total{worker="settlement",result="failed"}') == 1
    assert sample(text, 'usagegate_worker_items_total{worker="settlement"}') == 3
    with pytest.raises(httpx.ConnectError):
        async with httpx.AsyncClient(trust_env=False) as http:
            await http.get(url + "/healthz")


async def test_metrics_are_off_by_default_and_a_broken_client_does_no_harm() -> None:
    port = free_port()
    async with serve(Progress("operations", 60), port, {}), httpx.AsyncClient() as http:
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"G" * 100_000)  # longer than the reader's limit, and no end of line
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()
        assert (await http.get(f"http://127.0.0.1:{port}/metrics")).status_code == 404
        assert (await http.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200


@pytest.mark.usefixtures("tenant")
async def test_the_settlement_worker_reports_each_pass(
    store: AdmissionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: Any) -> int:
        raise psycopg.OperationalError("simulated outage")

    progress = Progress("settlement", 60)
    work = asyncio.create_task(settlement.worker(store.pool, 10, progress=progress))
    try:
        ok = 'usagegate_worker_passes_total{worker="settlement",result="ok"}'
        failed = 'usagegate_worker_passes_total{worker="settlement",result="failed"}'
        await wait_until(lambda: sample(progress.render(), ok) > 0)
        assert sample(progress.render(), failed) == 0
        monkeypatch.setattr(settlement, "process", fail)
        await wait_until(lambda: sample(progress.render(), failed) > 0)
    finally:
        work.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await work


async def test_api_metrics_count_every_outcome_once() -> None:
    measured = ApiMetrics()
    measured.admission("admitted", 0.004)
    measured.admission("admitted", 30.0)
    measured.admission("denied", 0.002)
    for status in (409, 422, 503, 413):
        measured.ingest_failed(status)
    text = measured.render({"idle": 1, "in_use": 2, "waiting": 0})
    name = "usagegate_admission_duration_seconds"
    assert sample(text, 'usagegate_admissions_total{decision="admitted"}') == 2
    assert sample(text, 'usagegate_admissions_total{decision="error"}') == 0
    assert sample(text, f'{name}_bucket{{outcome="admitted",le="0.0025"}}') == 0
    assert sample(text, f'{name}_bucket{{outcome="admitted",le="0.005"}}') == 1
    assert sample(text, f'{name}_bucket{{outcome="admitted",le="2.5"}}') == 1
    assert sample(text, f'{name}_bucket{{outcome="admitted",le="+Inf"}}') == 2
    assert sample(text, f'{name}_sum{{outcome="admitted"}}') == pytest.approx(30.004)
    for result in ("conflict", "invalid", "unavailable", "rejected"):
        assert sample(text, f'usagegate_ingest_batches_total{{result="{result}"}}') == 1
    assert sample(text, 'usagegate_db_pool_connections{state="in_use"}') == 2
