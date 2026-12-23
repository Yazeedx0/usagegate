import json
import platform
import statistics
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from usagegate_core.bounds import builtin_profiles, quote_bound
from usagegate_core.pricing import (
    BillableUsage,
    CatalogStack,
    PricingContext,
    SourceRef,
    builtin_catalog,
)
from usagegate_core.pricing.upstream.genai_prices import import_genai_prices
from usagegate_core.providers import adapter_for, normalize
from usagegate_core.usage import UsageRecord

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "packages" / "usagegate-core" / "tests" / "fixtures" / "providers"
AT = datetime(2026, 12, 20, 12, tzinfo=UTC)


def timed(label: str, func: Callable[[], object], repeat: int) -> None:
    samples = []
    for _ in range(repeat):
        start = time.perf_counter_ns()
        func()
        samples.append(time.perf_counter_ns() - start)
    samples.sort()
    p50 = samples[len(samples) // 2] / 1000
    p99 = samples[min(len(samples) - 1, len(samples) * 99 // 100)] / 1000
    print(f"| {label} | {repeat:,} | {p50:,.1f} | {p99:,.1f} |")


def fixture(name: str) -> dict[str, object]:
    data: dict[str, object] = json.loads((FIXTURES / name).read_text())
    return data


def read(protocol: str, api: str, response: object) -> UsageRecord:
    return normalize(adapter_for(protocol, api).respond(response))


def main() -> None:
    print("# M2 performance measurements")
    print(f"python {platform.python_version()}, {platform.platform()}, {platform.machine()}\n")

    cold = []
    for _ in range(5):
        start = time.perf_counter()
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from usagegate_core.pricing import builtin_catalog; builtin_catalog()",
            ],
            check=True,
        )
        cold.append(time.perf_counter() - start)
    median = statistics.median(cold)
    print(f"builtin catalog cold load incl. interpreter start (5 runs): median {median:.3f} s")

    catalog = builtin_catalog()
    start = time.perf_counter()
    stack = CatalogStack(catalog)
    elapsed = time.perf_counter() - start
    print(f"CatalogStack construction ({len(catalog.rules):,} rules): {elapsed:.3f} s")
    raw = (REPO / "catalog" / "upstream" / "genai-prices" / "data.json").read_bytes()
    source = SourceRef(
        source_id="genai-prices",
        name="g",
        uri="u",
        revision="r",
        license="MIT",
        retrieved_at=AT,
        upstream_published_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    start = time.perf_counter()
    import_genai_prices(raw, source=source, catalog_id="builtin", version="b")
    print(f"genai-prices import (942 KB, 3 providers): {time.perf_counter() - start:.3f} s\n")

    print("| operation | iterations | p50 µs | p99 µs |")
    print("|---|---|---|---|")
    record = read("anthropic", "messages", fixture("anthropic_message.json")["payload"])
    # tool.web_fetch.calls has no upstream price; it is excluded here (pricing refuses it).
    usage = BillableUsage(tuple((d, q) for d, q in record.confirmed if d != "tool.web_fetch.calls"))
    context = PricingContext.of("anthropic", "claude-sonnet-4-5-20250929", AT, {})
    timed(
        "price one Anthropic charge (7 dimensions, prefix-resolved model)",
        lambda: stack.price(usage, context),
        20_000,
    )
    timed(
        "settle (half-even) after pricing", lambda: stack.price(usage, context).settlement(), 20_000
    )
    timed("resolve model: exact id", lambda: stack.resolve_model("openai", "gpt-4o"), 20_000)
    timed(
        "resolve model: longest prefix",
        lambda: stack.resolve_model("anthropic", "claude-sonnet-4-5-20250929"),
        20_000,
    )
    chat, message, generated = (
        fixture(name)["payload"]
        for name in ("openai_chat.json", "anthropic_message.json", "gemini_generate.json")
    )
    timed("normalize OpenAI chat usage", lambda: read("openai", "chat.completions", chat), 20_000)
    timed(
        "normalize Anthropic message usage", lambda: read("anthropic", "messages", message), 20_000
    )
    timed("normalize Gemini usage", lambda: read("google", "generate_content", generated), 20_000)
    profiles = builtin_profiles()
    request = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 1024,
        "service_tier": "auto",
        "messages": [{"role": "user", "content": "x" * 4000}],
    }
    timed(
        "bound quote (Anthropic, 2 tiers options, non-strict)",
        lambda: quote_bound(
            request,
            provider="anthropic",
            api="messages",
            stack=stack,
            profiles=profiles,
            at=AT,
            strict=False,
        ),
        2_000,
    )

    events = fixture("anthropic_stream.json")["events"]
    if not isinstance(events, list):
        raise TypeError("anthropic_stream.json: events must be a list")
    delta = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "y" * 200},
    }
    for count in (1_000, 100_000):
        stream = adapter_for("anthropic", "messages")
        tracemalloc.start()
        stream.feed(events[0])
        for _ in range(count):
            stream.feed(delta)
        stream.feed(events[-2])
        stream.feed(events[-1])
        normalize(stream.report())
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(
            f"\nAnthropic stream accumulator, {count:,} content deltas of 200 chars: "
            f"peak traced memory {peak / 1024:.1f} KiB"
        )


if __name__ == "__main__":
    main()
