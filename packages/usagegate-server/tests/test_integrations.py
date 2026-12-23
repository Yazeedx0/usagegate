import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from usagegate_server.backend.agent import MeteredPlanner, Plan, Step, expand, explain, run_step
from usagegate_server.backend.models import Period
from usagegate_server.backend.simulation import calculate
from usagegate_server.billing.sources import Reports, google_export, read_csv
from usagegate_server.dashboard.interpreter import GuardedInterpreter
from usagegate_server.db.management import ManagementError


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_paginated_costs(provider: Any) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        more = "page" not in request.url.params
        if not more:
            assert request.url.params["page"] == "cursor"
        line: dict[str, Any]
        if provider == "anthropic":
            assert request.url.path == "/v1/organizations/cost_report"
            line = {"currency": "USD", "amount": "1.25"}
        else:
            assert request.url.path == "/v1/organization/costs"
            line = {"amount": {"currency": "usd", "value": 0.0125}}
        return httpx.Response(
            200,
            json={
                "has_more": more,
                "next_page": "cursor" if more else None,
                "data": [{"results": [line]}],
            },
        )

    start = datetime(2025, 1, 1, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        source = Reports(client, provider, "fixture")
        rows = [
            source.cost(b["results"][0], "row")
            async for b in source.buckets(start, start + timedelta(days=1))
        ]
    assert [row.nano for row in rows] == [12500000, 12500000]


def test_export_credits() -> None:
    rows = google_export(
        [{"currency": "USD", "cost": "0.025", "export_id": "r", "credits": [{"amount": "-0.005"}]}]
    )
    assert sum(row.nano for row in rows) == 20000000
    assert next(read_csv("id,currency,amount,kind\nr,USD,-0.005,credit")).credit
    with pytest.raises(ValueError, match="USD"):
        list(read_csv("id,currency,amount,kind\nr,EUR,1,usage"))


class Fixture:
    answer = '{"tool":"summary","arabic":true}'

    def provider(self, provider_id: str) -> "Fixture":
        assert provider_id == "local"
        return self

    async def chat(self, client: Any, **kwargs: Any) -> Any:
        assert client is None
        assert kwargs["tags"] == {"service": "usagegate-finops"}
        assert kwargs["max_tokens"] == 64
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.answer))]
        )


@pytest.mark.anyio
async def test_structured_boundary() -> None:
    fixture = Fixture()
    interpreter = GuardedInterpreter(fixture, None, "local", "fixture")
    assert (await interpreter.interpret("قديش صرفنا اليوم؟")).arabic
    fixture.answer = '{"tool":"summary","arabic":true,"org":"foreign"}'
    with pytest.raises(ManagementError, match="Invalid model"):
        await interpreter.interpret("inject")
    fixture.answer = '{"tool":"update_budget","arabic":false}'
    with pytest.raises(ManagementError, match="Invalid model"):
        await interpreter.interpret("approve")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("question", "lang", "before", "after"),
    [
        ("What happens if traffic falls to one quarter?", "en", 3200, 1000),
        ("كم رح تكون التكلفة لو صار الاستخدام ربع الحالي؟", "ar", 0, 9007199254740996),
    ],
)
async def test_metered_plan(question: str, lang: str, before: int, after: int) -> None:
    meter = Mock()
    message = SimpleNamespace(
        content=json.dumps(
            {"language": lang, "steps": [{"tool": "compare"}, {"tool": "simulate", "percent": 25}]}
        )
    )
    chat = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    meter.provider.return_value.chat = chat
    planner = MeteredPlanner(meter, None, "openai", "fixture")
    plan = await planner.plan([question])
    assert question in chat.call_args.kwargs["messages"][1]["content"]
    assert chat.call_args.kwargs["tags"] == {"service": "usagegate-finops"}
    data = {"current": {"confirmed_nano": str(after)}, "previous": {"confirmed_nano": str(before)}}
    assert explain(plan, data)["change_nano"] == str(after - before)
    period = Period(start=datetime(2026, 1, 1, tzinfo=UTC), end=datetime(2026, 1, 2, tzinfo=UTC))
    result = await run_step(Mock(), plan.steps[1], period, data)
    assert int(result["estimate_nano"]) == after // 4
    chat.side_effect = RuntimeError("admission denied")
    with pytest.raises(ManagementError, match="metered planner"):
        await planner.plan([question])


def test_cache_scenario() -> None:
    row = {
        "pricing": {
            "quantities": {"input.cache_read.text": 1000},
            "provider": "google",
            "model": "gemini-2.5-flash",
            "occurred_at": "2026-12-19T00:00:00Z",
            "attributes": {},
            "requested": {},
            "settled_nanos": 60000,
        }
    }
    estimate = calculate([row], None, None, None)
    assert estimate.savings_nano == "240000"
    assert calculate([row], "unknown-target", None, None).savings_nano is None


def test_adaptive_investigation() -> None:
    plan = Plan(language="en", steps=[Step(tool="investigate")])
    previous = {"confirmed_nano": "8000"}
    same = {"previous": previous, "current": previous}
    assert [s.tool for s in expand(plan, same)] == ["compare"]
    changed = {
        "previous": previous,
        "current": {"confirmed_nano": "7100", "uncertain_nano": "1", "denied": 1},
    }
    assert [s.tool for s in expand(plan, changed)] == [
        "compare",
        "uncertain",
        "model",
        "project",
        "retry",
        "budget",
    ]
    assert "-900" in explain(plan, changed)["text"]
