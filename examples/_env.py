import os

import usagegate


def client() -> usagegate.Client:
    """A UsageGate client configured from the environment (see examples/README.md)."""
    return usagegate.Client(
        server_url=os.environ["USAGEGATE_URL"],
        api_key=os.environ["USAGEGATE_API_KEY"],
        spool_dir=os.environ.get("USAGEGATE_SPOOL_DIR", ".usagegate-spool"),
    )


def async_client() -> usagegate.AsyncClient:
    return usagegate.AsyncClient(
        server_url=os.environ["USAGEGATE_URL"],
        api_key=os.environ["USAGEGATE_API_KEY"],
        spool_dir=os.environ.get("USAGEGATE_SPOOL_DIR", ".usagegate-spool"),
    )
