from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

_tags: ContextVar[Mapping[str, str]] = ContextVar("usagegate_tags", default=MappingProxyType({}))


@contextmanager
def tags(**values: str) -> Iterator[None]:
    """Add tags to every reservation made inside the block, for example one agent or one step.

    Blocks nest, and tasks and threads started with a copied context inherit the tags. Tags given
    to a single call win over these, and these win over the client's defaults.
    """
    token = _tags.set({**_tags.get(), **values})
    try:
        yield
    finally:
        _tags.reset(token)


def current_tags() -> Mapping[str, str]:
    return _tags.get()
