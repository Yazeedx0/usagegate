from usagegate_server.db.headless import (
    DEFAULT_SCOPES,
    HeadlessConfig,
    HeadlessInitError,
    apply_from_env,
    initialize,
)

# Public headless initialization facade (implementation lives in ``db.headless``).


__all__ = [
    "DEFAULT_SCOPES",
    "HeadlessConfig",
    "HeadlessInitError",
    "apply_from_env",
    "initialize",
]
