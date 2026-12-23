from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from typing import Final

from usagegate_server import __version__

# Prometheus text for this process. Labels have a small fixed set of values and never name an
# organization, project, key, model or customer.

CONTENT_TYPE: Final = "text/plain; version=0.0.4"
BUCKETS_S: Final = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
OUTCOMES: Final = ("admitted", "denied", "error")
INGEST_RESULTS: Final = ("ok", "conflict", "invalid", "unavailable", "rejected")
CONFLICT, INVALID, SERVER_ERROR = 409, 422, 500


def family(name: str, kind: str, text: str, samples: Iterable[str]) -> Iterator[str]:
    yield f"# HELP {name} {text}"
    yield f"# TYPE {name} {kind}"
    yield from samples


def process_families() -> Iterator[str]:
    yield from family("usagegate_up", "gauge", "Process is running.", ["usagegate_up 1"])
    build = f'usagegate_build_info{{version="{__version__}"}} 1'
    yield from family("usagegate_build_info", "gauge", "Build information.", [build])


class ApiMetrics:
    """What one API process did since it started."""

    def __init__(self) -> None:
        self.admissions: Counter[str] = Counter()
        self.ingest: Counter[str] = Counter()
        self._seconds = dict.fromkeys(OUTCOMES, 0.0)
        self._buckets: Counter[tuple[str, float]] = Counter()

    def admission(self, outcome: str, seconds: float) -> None:
        self.admissions[outcome] += 1
        self._seconds[outcome] += seconds
        for bound in BUCKETS_S:
            if seconds <= bound:
                self._buckets[outcome, bound] += 1

    def ingest_failed(self, status: int) -> None:
        if status == CONFLICT:
            self.ingest["conflict"] += 1
        elif status == INVALID:
            self.ingest["invalid"] += 1
        else:
            self.ingest["unavailable" if status >= SERVER_ERROR else "rejected"] += 1

    def render(self, connections: Mapping[str, int]) -> str:
        lines = [
            *process_families(),
            *family(
                "usagegate_admissions_total",
                "counter",
                "Admission decisions since process start.",
                (
                    f'usagegate_admissions_total{{decision="{outcome}"}} {self.admissions[outcome]}'
                    for outcome in OUTCOMES
                ),
            ),
            *family(
                "usagegate_admission_duration_seconds",
                "histogram",
                "Time to decide an admission, inside the server.",
                self._histogram(),
            ),
            *family(
                "usagegate_ingest_batches_total",
                "counter",
                "Batches of usage facts received since process start.",
                (
                    f'usagegate_ingest_batches_total{{result="{result}"}} {self.ingest[result]}'
                    for result in INGEST_RESULTS
                ),
            ),
            *family(
                "usagegate_db_pool_connections",
                "gauge",
                "Database connections of this process, and requests waiting for one.",
                (
                    f'usagegate_db_pool_connections{{state="{state}"}} {count}'
                    for state, count in connections.items()
                ),
            ),
        ]
        return "\n".join(lines) + "\n"

    def _histogram(self) -> Iterator[str]:
        name = "usagegate_admission_duration_seconds"
        for outcome in OUTCOMES:
            for bound in BUCKETS_S:
                count = self._buckets[outcome, bound]
                yield f'{name}_bucket{{outcome="{outcome}",le="{bound}"}} {count}'
            total = self.admissions[outcome]
            yield f'{name}_bucket{{outcome="{outcome}",le="+Inf"}} {total}'
            yield f'{name}_sum{{outcome="{outcome}"}} {self._seconds[outcome]:.6f}'
            yield f'{name}_count{{outcome="{outcome}"}} {total}'
