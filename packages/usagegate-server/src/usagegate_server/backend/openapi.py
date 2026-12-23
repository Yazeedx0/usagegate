import json
import secrets
from pathlib import Path

from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator
from usagegate_server.db.pool import PoolSettings, create_pool

# Export from the real FastAPI factory, with an unopened connection pool.


def generate(folder: Path) -> None:
    pool = create_pool(PoolSettings(conninfo="postgresql://localhost/usagegate"))
    schema = create_app(
        AdmissionStore(pool), Authenticator(pool, secrets.token_bytes(32))
    ).openapi()
    (folder / "openapi.json").write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
    rows = [
        "# Generated endpoint inventory",
        "",
        (
            "See openapi.json for parameter locations and schemas. "
            "The auth and error guides apply to every operation. HTML excluded."
        ),
        "",
        "| Method | Path | Operation | Purpose |",
        "|---|---|---|---|",
    ]
    for path, methods in sorted(schema["paths"].items()):
        if path.startswith("/dashboard"):
            continue
        for method, op in methods.items():
            rows.append(f"| {method.upper()} | `{path}` | {op['operationId']} | {op['summary']} |")
    (folder / "API_REFERENCE.md").write_text("\n".join(rows) + "\n")


if __name__ == "__main__":
    generate(Path("docs/frontend"))
