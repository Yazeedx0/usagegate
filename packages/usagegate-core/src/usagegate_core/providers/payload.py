from collections.abc import Mapping, Sequence

from usagegate_core.usage import InvalidUsageError, require_count

Payload = Mapping[str, object]


def is_object(obj: object) -> bool:
    """Plain JSON, or an SDK model. The core never imports a provider SDK, so it is duck-typed."""
    return isinstance(obj, Mapping) or callable(getattr(obj, "model_dump", None))


def read(obj: object, *names: str) -> object:
    """The first non-null field among alternative spellings (snake_case / camelCase).

    Reads single fields and never converts the object: that would copy generated content, once
    per stream event.
    """
    for name in names:
        found = obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)
        if found is not None:
            return found
    return None


def read_text(obj: object, *names: str) -> str | None:
    found = read(obj, *names)
    return found if isinstance(found, str) and found else None


def read_list(obj: object, *names: str) -> Sequence[object]:
    found = read(obj, *names)
    return found if isinstance(found, list | tuple) else ()


# --------------------------------------------------------------- reading a projected usage object
def value(payload: Payload, *names: str) -> object:
    for name in names:
        found = payload.get(name)
        if found is not None:
            return found
    return None


def count(payload: Payload, label: str, *names: str) -> int | None:
    found = value(payload, *names)
    return None if found is None else require_count(label, found)


def required_count(payload: Payload, label: str, *names: str) -> int:
    found = count(payload, label, *names)
    if found is None:
        raise InvalidUsageError(f"{label} is required but missing")
    return found


def child(payload: Payload, label: str, *names: str) -> Payload | None:
    found = value(payload, *names)
    if found is None or isinstance(found, Mapping):
        return found
    raise InvalidUsageError(f"{label} must be an object")


def text(payload: Payload, *names: str) -> str | None:
    found = value(payload, *names)
    return found if isinstance(found, str) else None


def items(payload: Payload, label: str, *names: str) -> list[Payload]:
    found = value(payload, *names)
    if found is None:
        return []
    if not isinstance(found, list) or not all(isinstance(item, Mapping) for item in found):
        raise InvalidUsageError(f"{label} must be a list of objects")
    return found
