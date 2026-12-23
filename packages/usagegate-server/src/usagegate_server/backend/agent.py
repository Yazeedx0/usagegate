import asyncio
import json
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import Field, ValidationError

from usagegate_server.backend import service, simulation
from usagegate_server.backend.access import Access
from usagegate_server.backend.events import frame
from usagegate_server.backend.models import Input, Period
from usagegate_server.dashboard.interpreter import MeteredClient
from usagegate_server.db import alerts, conversations
from usagegate_server.db.management import ManagementError, Row

# A model plans a bounded investigation. Only typed read calls reach financial services.


ACTIVE = ContextVar("investigation", default=False)


class Question(Input):
    question: str = Field(min_length=1, max_length=600)
    period: Period


class Step(Input):
    tool: Literal[
        "investigate",
        "feature",
        "agent",
        "credential",
        "model_switch",
        "cache_savings",
        "summary",
        "compare",
        "budget",
        "provider",
        "model",
        "customer",
        "project",
        "retry",
        "dimension",
        "uncertain",
        "forecast",
        "simulate",
        "invoice",
        "notifications",
        "reconciliation",
        "estimates",
        "threshold",
        "budget_change",
    ]
    target_model: str | None = Field(default=None, min_length=1, max_length=256)
    percent: int = Field(default=100, ge=1, le=1000)


class Plan(Input):
    language: Literal["ar", "en"]
    steps: list[Step] = Field(min_length=1, max_length=6)


class Planner(Protocol):
    async def plan(self, questions: list[str]) -> Plan: ...


@dataclass(frozen=True)
class MeteredPlanner:
    meter: MeteredClient
    client: Any
    provider: str
    model: str
    timeout: int = 15
    max_steps: int = 6

    async def plan(self, questions: list[str]) -> Plan:
        if ACTIVE.get():
            raise ManagementError(409, "Recursion rejected")
        guard = ACTIVE.set(True)
        try:
            async with asyncio.timeout(self.timeout):
                reply = await self.meter.provider(self.provider).chat(
                    self.client,
                    model=self.model,
                    max_tokens=300,
                    tags={"service": "usagegate-finops"},
                    messages=[
                        {
                            "role": "system",
                            "content": "Plan JSON only. Last question is current. "
                            "Use investigate for changes, spikes and anomalies. "
                            "Simulation percent means total relative volume. Schema "
                            + json.dumps(Plan.model_json_schema()),
                        },
                        {"role": "user", "content": json.dumps(questions, ensure_ascii=False)},
                    ],
                )
            plan = Plan.model_validate_json(reply.choices[0].message.content)
        except Exception as exc:
            raise ManagementError(503, "Invalid or unavailable metered planner") from exc
        else:
            if len(plan.steps) > self.max_steps:
                raise ManagementError(422, "Tool limit exceeded")
            return plan
        finally:
            ACTIVE.reset(guard)


async def run_step(ctx: Access, step: Step, period: Period, overview: Row) -> Row:
    name = step.tool
    if name in ("summary", "budget", "uncertain", "compare"):
        return overview
    if name in ("simulate", "model_switch", "cache_savings"):
        return await scenario_result(ctx, step, period, overview)
    if name in ("threshold", "budget_change"):
        return {
            "suggestion": name,
            "requires_confirmation": True,
            "proposal_api": "/v1/agent/proposals",
            "target": str(period.node) if period.node else None,
        }
    if name in ("invoice", "reconciliation", "notifications", "estimates"):
        async with ctx.transaction(admin=True) as (c, _):
            if name in ("invoice", "reconciliation"):
                data: Row = {"runs": await conversations.invoices(c, period)}
            elif name == "notifications":
                data = await alerts.diagnostics(c)
            else:
                data = {"estimates": await conversations.estimates(c, period)}
        return data
    if name == "forecast":
        return await forecast(ctx, period, overview)
    query = period.model_copy(update={"group": name, "limit": 20, "offset": 0})
    report = await service.analytics(ctx, query)
    return report.model_dump(mode="json")


async def forecast(ctx: Access, period: Period, overview: Row) -> Row:
    minimum = 7
    capacity = overview["capacity"]
    days = (period.end - period.start).days
    query = period.model_copy(update={"group": "day", "offset": 0, "limit": 367})
    rows = (await service.analytics(ctx, query)).points
    if (
        not capacity
        or len(capacity) != 1
        or days < minimum
        or len(rows) != days
        or sum(int(r.confirmed_nano or "0") > 0 for r in rows) < minimum
    ):
        return {"available": False, "reason": "Need complete active days and a single budget scope"}
    amounts = [int(r.confirmed_nano or "0") for r in rows]
    remaining = max(0, int(capacity[0]["remaining_nano"]))
    return {
        "estimated_days": remaining * days // sum(amounts),
        "history_days": days,
        "daily_range_nano": [str(min(amounts)), str(max(amounts))],
        "assumption": "Constant daily mean, no reset, changes or credits",
    }


def expand(plan: Plan, overview: Row) -> list[Step]:
    steps: list[Step] = []
    for step in plan.steps:
        if step.tool != "investigate":
            steps.append(step)
            continue
        current = overview["current"]
        steps.append(Step(tool="compare"))
        if int(current.get("uncertain_nano", 0)) or int(current.get("provisional_nano", 0)):
            steps.append(Step(tool="uncertain"))
        if int(current["confirmed_nano"]) != int(overview["previous"]["confirmed_nano"]):
            steps.extend([Step(tool="model"), Step(tool="project"), Step(tool="retry")])
        if current.get("denied"):
            steps.append(Step(tool="budget"))
    return steps[:6]


def explain(plan: Plan, overview: Row, results: list[Row] | None = None) -> Row:
    amount = int(overview["current"]["confirmed_nano"])
    delta = amount - int(overview["previous"]["confirmed_nano"])
    arabic = plan.language == "ar"
    text = (
        f"المصروف المؤكد {amount} نانو دولار. التغيّر عن الفترة السابقة {delta:+}."
        if arabic
        else f"Confirmed spend was {amount} nano-USD, {delta:+} versus the previous period."
    )
    evidence = []
    for result in results or []:
        data = result["data"]
        if data.get("savings_nano") is not None:
            value = data["savings_nano"]
            text += (
                f" الوفر التقديري {value} نانو دولار."
                if arabic
                else f" Estimated savings were {value} nano-USD."
            )
            evidence.append(
                {
                    "tool": result["tool"],
                    "savings_nano": value,
                    "compared_attempts": data["compared_attempts"],
                }
            )
        if data.get("estimate_nano") is not None:
            estimate = data["estimate_nano"]
            text += (
                f" المصروف المتوقع {estimate} نانو دولار."
                if arabic
                else f" The scenario would cost {estimate} nano-USD."
            )
            evidence.append({"tool": result["tool"], "estimate_nano": estimate})
        points = [p for p in data.get("points", []) if p.get("confirmed_nano") is not None]
        if points:
            top = max(points, key=lambda p: int(p["confirmed_nano"]))
            evidence.append(
                {
                    "tool": result["tool"],
                    "largest_returned_group": top,
                    "coverage": data["coverage"],
                }
            )
    return {
        "change_nano": str(delta),
        "text": text,
        "evidence": "/v1/analytics/overview",
        "findings": evidence,
        "causality": "unverified",
    }


async def investigate(
    ctx: Access, conversation: UUID, b: Question, planner: Planner
) -> AsyncIterator[str]:
    turn = uuid4()
    async with ctx.transaction(admin=True) as (c, user):
        prior = await conversations.turns(c, user, conversation)
        await conversations.start(c, user, conversation, b.question, turn)
    yield frame("started", {"turn": turn})
    try:
        async with asyncio.timeout(45):
            plan = await planner.plan(
                [r["question"] for r in reversed(prior[:3]) if r["answer"]] + [b.question]
            )
            overview = await service.overview(ctx, b.period)
            results = []
            for step in expand(plan, overview):
                async with ctx.transaction(admin=True) as (c, user):
                    yield_cancel = not await conversations.active(c, user, turn)
                if yield_cancel:
                    yield frame("cancelled", {"turn": turn})
                    return
                yield frame("tool", step.model_dump())
                result = {"tool": step.tool, "data": await run_step(ctx, step, b.period, overview)}
                results.append(result)
                yield frame("result", result)
            answer = {
                "period": b.period.model_dump(mode="json"),
                "results": results,
                "summary": explain(plan, overview, results),
            }
            async with ctx.transaction(admin=True) as (c, user):
                await conversations.finish(
                    c, user, turn, json.loads(json.dumps(answer, default=str))
                )
            yield frame("complete", answer["summary"])
    except (ManagementError, TimeoutError, ValidationError):
        yield frame("failed", {"turn": turn, "detail": "Investigation unavailable"})


async def scenario_result(ctx: Access, step: Step, period: Period, overview: Row) -> Row:
    name = step.tool
    if name in ("model_switch", "cache_savings"):
        if name == "model_switch" and not step.target_model:
            return {"available": False, "reason": "Choose a target model"}
        scenario = simulation.Scenario(
            period=period, target_model=step.target_model if name == "model_switch" else None
        )
        return (await simulation.simulate(ctx, scenario)).model_dump()
    return {
        "estimate_nano": str(int(overview["current"]["confirmed_nano"]) * step.percent // 100),
        "assumption": "Constant unit rates and mix",
        "volume_percent": step.percent,
    }
