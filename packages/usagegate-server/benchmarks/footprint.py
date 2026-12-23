# ruff: noqa: S603, S607, S310

import argparse
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

# Measured deployment footprint probe (idle/loaded CPU+RAM, startup and /readyz latency).
#
# Usage (from the repo; requires Docker):
#   uv run python packages/usagegate-server/benchmarks/footprint.py     --compose-file
# /path/compose.yaml --env-file /path/.env --project usagegate
#
# Only values actually observed are reported. Run on your target hardware before sizing.


def _compose(
    args: argparse.Namespace, *command: str, capture: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "compose",
            "--project-name",
            args.project,
            "--env-file",
            args.env_file,
            "-f",
            args.compose_file,
            *command,
        ],
        capture_output=capture,
        text=True,
        check=False,
    )


def _containers(args: argparse.Namespace) -> list[str]:
    result = _compose(args, "ps", "-q")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _stats(args: argparse.Namespace) -> dict[str, Any]:
    ids = _containers(args)
    if not ids:
        return {"containers": [], "cpu_percent_sum": 0, "memory_mib_sum": 0}
    result = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids],
        capture_output=True,
        text=True,
        check=False,
    )
    rows = []
    cpu_total = 0.0
    memory_total = 0
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        cpu = round(float(item.get("CPUPerc", "0%").rstrip("%")), 2)
        mem_bytes = _parse_memory(item.get("MemUsage", "0B / 0B").split("/")[0].strip())
        memory_mib = round(mem_bytes / (1024 * 1024), 1)
        rows.append({"name": item.get("Name"), "cpu_percent": cpu, "memory_mib": memory_mib})
        cpu_total += cpu
        memory_total += memory_mib
    return {
        "containers": rows,
        "cpu_percent_sum": round(cpu_total, 2),
        "memory_mib_sum": round(memory_total, 1),
    }


def _parse_memory(text: str) -> int:
    units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "kB": 1000, "MB": 1000**2}
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)", text.strip())
    if match is None:
        return 0
    try:
        number = float(match.group(1))
    except ValueError:
        return 0
    return int(number * units.get(match.group(2), 1))


def _ready_latency(url: str, samples: int) -> dict[str, Any]:
    times: list[int] = []
    for _ in range(max(1, samples)):
        start = time.perf_counter_ns()
        try:
            with urllib.request.urlopen(url + "/readyz", timeout=5) as response:
                response.read()
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        times.append((time.perf_counter_ns() - start) // 1000)
    times.sort()
    if not times:
        return {"samples": 0}

    def pick(fraction: int, hundred: int) -> int:
        index = min(len(times) - 1, (len(times) * fraction) // hundred)
        return times[index]

    return {
        "samples": len(times),
        "p50_us": pick(50, 100),
        "p95_us": pick(95, 100),
        "p99_us": pick(99, 100),
    }


def _measure_startup(args: argparse.Namespace) -> dict[str, Any]:
    _compose(args, "down", "--remove-orphans")
    start = time.perf_counter()
    up = _compose(args, "up", "-d", "--remove-orphans")
    if up.returncode != 0:
        return {"error": up.stderr[-500:]}
    deadline = start + 240
    while time.perf_counter() < deadline:
        try:
            with urllib.request.urlopen(args.url + "/readyz", timeout=2) as response:
                if response.status == 200:
                    return {"startup_ms": int((time.perf_counter() - start) * 1000)}
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.5)
    return {"error": "ready timeout"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compose-file", required=True)
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--project", default="usagegate")
    parser.add_argument("--url", default="http://localhost:8491")
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--measure-startup", action="store_true")
    args = parser.parse_args()
    report: dict[str, Any] = {
        "method": "docker stats once (CPU cumulative since start; prefer after warmup)",
        "idle": _stats(args),
        "readyz": _ready_latency(args.url, args.samples),
    }
    if args.measure_startup:
        report["startup"] = _measure_startup(args)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
