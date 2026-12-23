from collections.abc import Iterator
from typing import Any

import pytest

from usagegate.shipping import SpoolRuntime


@pytest.fixture(autouse=True)
def close_forgotten_clients(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Close clients that a test left open. This goes through the SDK's own close(), so a handle
    that close() forgets still fails the test as an unclosed database."""
    runtimes: list[SpoolRuntime] = []
    create = SpoolRuntime.__init__

    def remember(self: SpoolRuntime, *args: Any, **settings: Any) -> None:
        create(self, *args, **settings)
        runtimes.append(self)

    monkeypatch.setattr(SpoolRuntime, "__init__", remember)
    yield
    for runtime in runtimes:
        runtime.close(timeout=0)
