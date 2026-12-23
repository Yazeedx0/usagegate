import json
import secrets
from pathlib import Path

from fastapi.routing import APIRoute

from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator
from usagegate_server.backend import auth_routes, chat_routes, discovery_routes, job_routes
from usagegate_server.backend.openapi import generate
from usagegate_server.db.pool import PoolSettings, create_pool


def test_compatibility(tmp_path: Path) -> None:
    generate(tmp_path)
    snapshot = json.loads((tmp_path / "openapi.json").read_text())
    baseline = json.loads(Path(__file__).with_name("operations.json").read_text())
    assert len(baseline) == 58
    for key, identifier in baseline.items():
        method, url = key.split()
        assert snapshot["paths"][url][method]["operationId"] == identifier
    assert (
        snapshot["components"]["schemas"]["Totals"]["properties"]["confirmed_nano"]["type"]
        == "string"
    )


def test_examples() -> None:
    folder = Path(__file__).resolve().parents[3] / "docs/frontend"
    examples = json.loads((folder / "examples/operations.json").read_text())
    document = json.loads((folder / "openapi.json").read_text())
    app = create_app(
        AdmissionStore(pool := create_pool(PoolSettings(conninfo="postgresql://localhost/test"))),
        Authenticator(pool, secrets.token_bytes(32)),
    )
    assert app.openapi() == document
    routes = [
        *app.routes,
        *auth_routes.router(pool).routes,
        *chat_routes.router.routes,
        *job_routes.router.routes,
        *discovery_routes.router.routes,
    ]
    operations = set()
    checked = set()
    for path, methods in document["paths"].items():
        if path.startswith("/dashboard"):
            continue
        for method, op in methods.items():
            operations.add(op["operationId"])
            example = examples[op["operationId"]]
            assert example["method"] == method.upper()
            assert str(example["status"]) in op["responses"]
            for route in routes:
                if (
                    not isinstance(route, APIRoute)
                    or route.path != path
                    or method.upper() not in (route.methods or set())
                ):
                    continue
                checked.add(op["operationId"])
                if route.body_field:
                    _, errors = route.body_field.validate(example["body"], {}, loc=("body",))
                    assert not errors, (path, errors)
                if route.response_field:
                    _, errors = route.response_field.validate(
                        example["response"], {}, loc=("response",)
                    )
                    assert not errors, (path, errors)
    assert set(examples) == operations == checked
