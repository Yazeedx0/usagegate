from pathlib import Path
from typing import Any

import httpx
import httpx2
import openai
import pytest

import usagegate
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.backend.agent import MeteredPlanner
from usagegate_server.db.management import ManagementError


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [0, 10**12])
async def test_guarded_sdk(tenant: Any, pool: Any, store: Any, tmp_path: Path, limit: int) -> None:
    calls = []

    def provider(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-local",
                "object": "chat.completion",
                "model": "gpt-4o-mini",
                "created": 1797638400,
                "service_tier": "default",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": '{"language":"en","steps":[{"tool":"credential"}]}',
                        },
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
            },
        )

    node = tenant.node(limit, selector={"service": "usagegate-finops"})
    pepper = b"x" * 32
    key = await issue_key(
        pool, pepper, tenant.org_id, frozenset({Scope.ADMIT, Scope.INGEST}), subtree=node
    )
    app = create_app(store, Authenticator(pool, pepper))
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://local") as http,
        usagegate.AsyncClient(
            server_url="https://local",
            http=http,
            api_key=key.token,
            spool_dir=tmp_path / "sdk",
            ship=False,
        ) as meter,
        openai.AsyncOpenAI(
            api_key="fixture",
            base_url="https://local/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider)),
        ) as client,
    ):
        planner = MeteredPlanner(meter, client, "openai", "gpt-4o-mini")
        question = ["Which access key accounted for the most spending last Tuesday?"]
        if limit:
            plan = await planner.plan(question)
            assert plan.steps[0].tool == "credential"
            assert calls == ["/v1/chat/completions"]
        else:
            with pytest.raises(ManagementError, match="metered planner"):
                await planner.plan(question)
            assert not calls
        assert tenant.query("select state from reservations") == [
            {"state": "HELD" if limit else "DENIED"}
        ]
