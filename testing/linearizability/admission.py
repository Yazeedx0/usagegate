from dataclasses import dataclass
from functools import cache

_MAX_OPERATIONS = 20


@dataclass(frozen=True, slots=True)
class AdmissionOperation:
    invoked_ns: int
    completed_ns: int
    bound_nano: int
    admitted: bool


def is_linearizable(history: list[AdmissionOperation], limit_nano: int) -> bool:
    """Return whether a history has a legal sequential admission ordering.

    Admitted operations consume capacity; denied operations require insufficient capacity at
    their linearization point. The search memoizes the set of completed operations, the last
    operation, and consumed capacity, so a denied operation never causes state explosion beyond
    the short test history.
    """
    if limit_nano < 0 or any(op.bound_nano < 1 for op in history):
        return False
    ordered = tuple(sorted(enumerate(history), key=lambda item: item[1].invoked_ns))
    operations = tuple(op for _, op in ordered)
    count = len(operations)
    if count > _MAX_OPERATIONS:
        raise ValueError(f"the exhaustive checker is limited to {_MAX_OPERATIONS} operations")

    @cache
    def search(done: int, last: int, used: int) -> bool:
        if done == (1 << count) - 1:
            return True
        previous = operations[last] if last >= 0 else None
        for index, operation in enumerate(operations):
            bit = 1 << index
            if done & bit:
                continue
            if previous is not None and operation.completed_ns < previous.invoked_ns:
                continue  # operation finished before the previous operation began
            if operation.admitted:
                if used + operation.bound_nano > limit_nano:
                    continue
                next_used = used + operation.bound_nano
            else:
                if used + operation.bound_nano <= limit_nano:
                    continue
                next_used = used
            if search(done | bit, index, next_used):
                return True
        return False

    return search(0, -1, 0)
