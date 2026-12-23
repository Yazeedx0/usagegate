import asyncio
import importlib.util
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import openai
import psycopg
import pytest
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from sdk_harness import anyio_backend_fixture  # noqa: F401 - pytest fixtures
from test_batches import charge as batch_charge
from test_batches import items as batch_items
from test_batches import sdk as batch_sdk
from testing.fake_provider import Billed, FakeProvider, Step
from testing.fake_provider.batches import FakeBatches
from testing.stack import LocalStack

import usagegate
from usagegate_core.money import round_settlement, sum_nano
from usagegate_core.pricing import builtin_catalog_for
from usagegate_core.pricing.engine import BillableUsage, CatalogStack, PricingContext

# End to end with every real component: the public SDK driving the real openai SDK against
# the fake provider, the real admission/ingest API process, real PostgreSQL, and the real
# settlement poster. The provider's billing log is the independent source of truth.

CHAT: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 64,
}


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    try:
        running = start_cluster()
    except PostgresUnavailableError as error:
        if os.environ.get("USAGEGATE_REQUIRE_POSTGRES") == "1":
            pytest.fail(f"PostgreSQL required but unavailable: {error}")
        pytest.skip(f"PostgreSQL unavailable: {error}")
    yield running
    running.stop()


@pytest.mark.usefixtures("cluster")
def test_budget_demo_holds_the_ten_dollar_cap() -> None:
    """examples/budget_demo.py end to end (smaller run): ledger == provider bill, caps held."""
    path = Path(__file__).resolve().parents[3] / "examples" / "budget_demo.py"
    spec = importlib.util.spec_from_file_location("example_budget_demo", path)
    assert spec is not None
    assert spec.loader is not None
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    assert demo.main(["--calls", "90", "--rate", "45", "--threads", "16"]) == 0


def test_stopped_worker_leaves_no_settlement_in_flight(cluster: Cluster, tmp_path: Path) -> None:
    """PostgreSQL finishes a killed worker's transaction; the report must not run before that."""
    local = LocalStack(create_database(cluster))
    local.start()
    try:
        org = local.create_org()
        root = local.create_node(org, 10**12, name="root")
        fake = FakeProvider(default=Step(output_tokens=40))
        with usagegate.Client(
            server_url=local.url, api_key=local.issue_key(org), spool_dir=tmp_path / "spool"
        ) as ug:
            ug.openai.chat(sdk(fake), **CHAT)
            assert ug.flush(30)
        with psycopg.connect(local.database.admin_dsn, autocommit=True) as conn:
            # Keep the worker's posting transaction open long enough to be killed inside it.
            conn.execute(
                "CREATE FUNCTION usagegate.test_slow_post() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN PERFORM pg_sleep(0.3); RETURN NULL; END $$"
            )
            conn.execute(
                "CREATE TRIGGER test_slow_post AFTER UPDATE OF posted_at ON usagegate.event_inbox "
                "FOR EACH STATEMENT EXECUTE FUNCTION usagegate.test_slow_post()"
            )
            local.start_worker()
            deadline = time.monotonic() + 30
            while not conn.execute(
                "SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event = 'PgSleep'"
            ).fetchone():
                assert time.monotonic() < deadline, "the worker never started posting"
                time.sleep(0.005)
        local.stop_worker()
        assert local.post_all(org) == []
        counter = local.counter(org, root)
        assert counter["held_nano"] == 0
        assert counter["spent_nano"] == provider_bill(fake.billing)
    finally:
        local.stop()


@pytest.fixture(scope="module")
def stack(cluster: Cluster) -> Iterator[LocalStack]:
    local = LocalStack(create_database(cluster))
    local.start()
    yield local
    local.stop()


def sdk(fake: FakeProvider) -> openai.OpenAI:
    return openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )


def provider_bill(
    billing: list[Billed], model: str = "gpt-4o-mini", provider: str = "openai"
) -> int:
    """What the provider's own log says was billed, priced independently of UsageGate."""
    stack = CatalogStack(builtin_catalog_for(provider))
    at = datetime.now(UTC)
    total = []
    for line in billing:
        if not line.billed:
            continue
        usage = BillableUsage.of(
            {"input.text": line.input_tokens, "output.text": line.output_tokens}
        )
        attributes = {"service_tier": "default"} if provider == "openai" else {}
        context = PricingContext.of(provider, model, at, attributes)
        charge = stack.price(usage, context)
        total.append(round_settlement(charge.exact_total).rounded)
    return sum_nano(total).nanos


@pytest.mark.invariant("R7")
def test_concurrent_budget_is_enforced_and_ledger_matches_the_provider(
    stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    probe = usagegate.Client(
        server_url=stack.url, api_key=key, spool_dir=tmp_path / "probe", ship=False
    )
    bound = probe.quote("openai", "chat.completions", CHAT).hold_nano
    probe.close()
    limit = 12 * bound
    root = stack.create_node(org, limit, name="root")
    fake = FakeProvider(default=Step(output_tokens=40))
    denied = 0
    lock = threading.Lock()

    with usagegate.Client(server_url=stack.url, api_key=key, spool_dir=tmp_path / "spool") as ug:
        client = sdk(fake)

        def worker() -> None:
            nonlocal denied
            for _ in range(8):
                try:
                    ug.openai.chat(client, tags={"team": "search"}, **CHAT)
                except usagegate.BudgetExceeded:
                    with lock:
                        denied += 1

        threads = [threading.Thread(target=worker) for _ in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert ug.flush(30)

    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    billed = provider_bill(fake.billing)
    assert denied > 0
    assert counter["held_nano"] == 0
    assert counter["uncertain_nano"] == 0
    assert counter["spent_nano"] == billed  # ledger == provider bill, to the nano
    assert counter["spent_nano"] <= limit
    assert len(fake.billing) + denied == 24 * 8


@pytest.mark.invariant("R7")
def test_uncertain_attempt_stays_charged_until_resolved(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10**12, name="root")
    fake = FakeProvider([Step(status=500, bill=True), Step()])
    with usagegate.Client(
        server_url=stack.url, api_key=key, spool_dir=tmp_path / "spool", sleep=lambda _seconds: None
    ) as ug:
        bound = ug.quote("openai", "chat.completions", CHAT).hold_nano
        ug.openai.chat(sdk(fake), **CHAT)
        assert ug.flush(30)
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    exact = provider_bill([b for b in fake.billing if b.status == 200])
    assert counter["held_nano"] == 0
    assert counter["spent_nano"] == exact
    # The failed attempt may have been billed (it was): it is never released. The M5 poster
    # holds the logical call's whole unconfirmed remainder as uncertain (hold + top-up − exact),
    # which is at least the uncertain attempt's bound (conservative).
    assert counter["uncertain_nano"] == 2 * bound - exact
    assert counter["uncertain_nano"] >= bound


def test_denial_and_abandonment_leave_no_residue(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 1, name="tiny")
    fake = FakeProvider()
    with usagegate.Client(server_url=stack.url, api_key=key, spool_dir=tmp_path / "s") as ug:
        with pytest.raises(usagegate.BudgetExceeded):
            ug.openai.chat(sdk(fake), **CHAT)
        with ug.reserve(usagegate.Bound.manual(provider="openai", api="chat.completions",
                                                model="gpt-4o-mini", nano=1)):  # fmt: skip
            pass  # admitted, never dispatched: abandoned and released
        assert ug.flush(30)
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    assert (counter["held_nano"], counter["uncertain_nano"], counter["spent_nano"]) == (0, 0, 0)
    assert fake.seen == []


@pytest.mark.anyio
async def test_async_client_end_to_end(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = await asyncio.to_thread(stack.issue_key, org)
    root = stack.create_node(org, 10**12, name="root")
    fake = FakeProvider()
    client = openai.AsyncOpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.AsyncClient(transport=fake.async_transport(httpx2)),
    )
    async with usagegate.AsyncClient(
        server_url=stack.url, api_key=key, spool_dir=tmp_path / "spool"
    ) as ug:
        await ug.openai.chat(client, **CHAT)
        stream = await ug.openai.chat_stream(client, **CHAT)
        async for _ in stream:
            pass
        assert await ug.flush(30)
    assert await asyncio.to_thread(stack.post_all, org) == []
    counter = stack.counter(org, root)
    assert counter["held_nano"] == 0
    assert counter["spent_nano"] == provider_bill(fake.billing) > 0


def test_compatible_provider_is_priced_from_its_own_catalog(
    stack: LocalStack, tmp_path: Path
) -> None:
    """Server ingest prices a registry provider with its per-provider builtin catalog; an
    attribute with no documented semantics for that provider is held unpriced, never zero."""
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10**12, name="root")
    priced = FakeProvider(default=Step(service_tier=None))
    tiered = FakeProvider()  # echoes OpenAI's "service_tier": undocumented for Groq
    request = {**CHAT, "model": "llama-3.3-70b-versatile"}
    with usagegate.Client(server_url=stack.url, api_key=key, spool_dir=tmp_path / "s") as ug:
        ug.provider("groq").chat(sdk(priced), **request)
        held = ug.provider("groq").chat(sdk(tiered), **request)
        assert held.service_tier == "default"
        assert ug.flush(30)
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    expected = provider_bill(priced.billing, "llama-3.3-70b-versatile", "groq")
    assert counter["spent_nano"] == expected > 0
    suspense = stack.query(org, "SELECT provider, unpriced_code FROM unpriced_suspense")
    assert suspense == [{"provider": "groq", "unpriced_code": suspense[0]["unpriced_code"]}]
    assert counter["held_nano"] + counter["uncertain_nano"] > 0  # suspense keeps capacity


def test_nothing_in_the_database_waits_for_inference(stack: LocalStack, tmp_path: Path) -> None:
    """More calls than the server has connections, all of them inside the provider at once."""
    calls = 30  # the pool of the local server has at most 20 connections
    org = stack.create_org()
    root = stack.create_node(org, 10**12, name="root")
    fake = FakeProvider(default=Step(output_tokens=40))
    real = fake.transport(httpx2)
    inside = threading.Barrier(calls + 1)
    answer = threading.Event()

    def slow_inference(request: httpx2.Request) -> httpx2.Response:
        inside.wait(30)
        assert answer.wait(30)
        response: httpx2.Response = real.handle_request(request)
        return response

    provider = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=httpx2.MockTransport(slow_inference)),
    )
    with (
        usagegate.Client(
            server_url=stack.url, api_key=stack.issue_key(org), spool_dir=tmp_path / "spool"
        ) as ug,
        ThreadPoolExecutor(calls) as threads,
        psycopg.connect(stack.database.admin_dsn, autocommit=True) as conn,
    ):
        pending = [
            threads.submit(ug.openai.chat, provider, timeout=60, **CHAT) for _ in range(calls)
        ]
        try:
            inside.wait(30)
            # A connection returns to the pool a moment after its answer was sent.
            deadline = time.monotonic() + 10
            while busy := conn.execute(
                "SELECT state, query FROM pg_stat_activity WHERE datname=current_database() "
                "AND usename='usagegate_app' AND (state <> 'idle' OR xact_start IS NOT NULL)"
            ).fetchall():
                assert time.monotonic() < deadline, busy
                time.sleep(0.01)
            assert stack.counter(org, root)["held_nano"] > 0
            assert ug.openai.chat(sdk(fake), **CHAT).usage is not None  # admission still works
        finally:
            answer.set()
        assert len([p.result(30) for p in pending]) == calls
        assert ug.flush(30)
    assert stack.post_all(org) == []
    assert stack.counter(org, root)["spent_nano"] == provider_bill(fake.billing)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "google"])
def test_a_batch_is_charged_at_batch_prices_by_another_process(
    provider: str, stack: LocalStack, tmp_path: Path
) -> None:
    """Submitted by one client, settled by another; settling twice has no second effect."""
    org = stack.create_org()
    root = stack.create_node(org, 10**12, name="root")
    fake = FakeBatches(script={"r3": "missing"})
    api = batch_sdk(provider, fake)
    names = [f"r{n}" for n in range(5)]
    settings: dict[str, Any] = {
        "server_url": stack.url,
        "api_key": stack.issue_key(org),
        "spool_dir": tmp_path / "spool",
    }
    with usagegate.Client(**settings) as ug:
        hold = ug.provider(provider).submit_batch(api, batch_items(provider, *names)).id
        assert ug.flush(30)
    before = stack.counter(org, root)
    assert before["held_nano"] > 0
    assert before["spent_nano"] == 0

    fake.state = "done"
    ticket = tmp_path / "spool" / "batches" / f"{hold}.json"
    copy = ticket.read_bytes()
    for _ in range(2):
        ticket.write_bytes(copy)
        with usagegate.Client(**settings) as ug:
            batch = ug.provider(provider).batch(api, hold)
            batch.wait()
            batch.settle()
            assert ug.flush(30)
        assert stack.post_all(org) == []
        counter = stack.counter(org, root)
        assert len(fake.billed) == 4
        assert counter["spent_nano"] == 4 * batch_charge(provider, batch=True)
        assert counter["held_nano"] == 0
        # One request is unresolved: the server keeps what the others did not use.
        assert counter["uncertain_nano"] == before["held_nano"] - counter["spent_nano"]
