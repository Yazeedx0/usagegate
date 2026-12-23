import json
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
from usagegate_server.dashboard.interpreter import GuardedInterpreter
from usagegate_server.db.management import ManagementError

# Deterministic contract tests for real SDK/model integration without paid calls.


PEPPER = b"f" * 32


@pytest.mark.anyio
async def test_real_model_sdk_contract_without_paid_calls(
    tenant: Any, pool: Any, store: Any, tmp_path: Path
) -> None:
    node = tenant.node(10 * 10**9, selector={"service": "usagegate-finops"})
    key = await issue_key(
        pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT, Scope.INGEST}), subtree=node
    )
    calls: list[dict[str, Any]] = []
    answer = {
        "content": json.dumps(
            {"language": "en", "steps": [{"tool": "notifications"}, {"tool": "estimates"}]}
        ),
        "classification": '{"tool":"summary","arabic":false}',
    }

    def provider(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        calls.append(body)
        if "Classify only" in body["messages"][0]["content"]:
            content = answer["classification"]
        else:
            content = answer["content"]
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-contract",
                "object": "chat.completion",
                "model": "gpt-4o-mini",
                "created": 1797638400,
                "service_tier": "default",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
            },
        )

    app = create_app(store, Authenticator(pool, PEPPER))
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://local") as http,
        usagegate.AsyncClient(
            server_url="https://local",
            http=http,
            api_key=key.token,
            spool_dir=tmp_path / "sdk-contract",
            ship=False,
        ) as meter,
        openai.AsyncOpenAI(
            api_key="local-contract",
            base_url="https://local/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider)),
        ) as client,
    ):
        planner = MeteredPlanner(meter, client, "openai", "gpt-4o-mini")
        plan = await planner.plan(["Which evidence is unresolved?"])
        assert [step.tool for step in plan.steps] == ["notifications", "estimates"]
        interpreter = GuardedInterpreter(meter, client, "openai", "gpt-4o-mini")
        intent = await interpreter.interpret("What changed today?")
        assert (intent.tool, intent.arabic) == ("summary", False)
        assert len(calls) == 2
        # Each guarded model call obtained an admission reservation in UsageGate.
        assert tenant.query("select state from reservations") == [
            {"state": "HELD"},
            {"state": "HELD"},
        ]
        # Deterministic invalid model output is rejected at the structured boundary.
        answer["content"] = '{"language":"en","steps":[{"tool":"sql"}]}'
        with pytest.raises(ManagementError, match="Invalid or unavailable metered planner"):
            await planner.plan(["Malformed plan?"])
        answer["classification"] = '{"tool":"update_budget","arabic":false}'
        with pytest.raises(ManagementError, match="Invalid model"):
            await interpreter.interpret("Forbidden action?")
