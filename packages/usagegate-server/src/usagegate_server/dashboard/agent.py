from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator

from usagegate_server.dashboard.analytics import usd
from usagegate_server.db import alerts as alert_store
from usagegate_server.db import customers as customer_store
from usagegate_server.db.analytics import nodes
from usagegate_server.db.management import (
    Connection,
    ManagementError,
    Row,
    change_budget,
    current,
    history,
)
from usagegate_server.db.sessions import Session
from usagegate_server.management.models import Budget, Change, CustomerChange, Policy

# Local scripted analyst. Only the operator form may create an action proposal.


class Intent(BaseModel, extra="forbid"):
    tool: Literal["summary", "remaining", "uncertain", "compare", "simulate"]
    arabic: bool


class Interpreter(Protocol):
    async def interpret(self, question: str) -> Intent: ...


class Scripted:
    async def interpret(self, question: str) -> Intent:
        text = question.casefold()
        arabic = any("\u0600" <= x <= "\u06ff" for x in text)
        for tool, words in [
            ("remaining", ("remaining", "left", "ضايل", "باقي")),
            ("uncertain", ("uncertain", "مؤكد")),
            ("compare", ("increase", "why", "compare", "ليش", "ارتفع")),
            ("simulate", ("double", "twice", "ضعف")),
        ]:
            if any(w in text for w in words):
                return Intent.model_validate({"tool": tool, "arabic": arabic})
        return Intent(tool="summary", arabic=arabic)


def explain(intent: Intent, data: Row) -> str:
    total = data["total"]
    before = data["previous"]
    values = {
        "summary": ("Confirmed spend", "المصروف المؤكد", total),
        "remaining": ("Current window remaining", "اللي ضايل من الميزانية", data["remaining"]),
        "uncertain": ("Uncertain exposure", "تكلفة لسه مش مؤكدة", data["uncertain"]),
        "compare": ("Change from previous period", "الفرق عن الفترة السابقة", total - before),
        "simulate": (
            "Estimate at double volume, same mix and rates",
            "تقدير لضعف الاستخدام بنفس الأسعار والتوزيع",
            total * 2,
        ),
    }
    en, ar, value = values[intent.tool]
    answer = f"{ar if intent.arabic else en} · {usd(value)}"
    if intent.tool == "compare" and before:
        answer += f" ({(total - before) * 100 / before:+.1f}%)"
    return answer


class Action(BaseModel, extra="forbid"):
    node: UUID | None = None
    operation: Literal[
        "increase",
        "reduce",
        "pause",
        "resume",
        "threshold",
        "set_limit",
        "customer_plan",
        "customer_override",
        "customer_suspend",
        "customer_resume",
        "acknowledge_alert",
        "resolve_alert",
    ]
    percent: int = Field(default=100, ge=1, le=100)
    limit_nano: int | None = Field(default=None, ge=0, le=10**18)
    customer: str | None = Field(default=None, min_length=1, max_length=128)
    plan: UUID | None = None
    overrides: dict[str, int] = Field(default_factory=dict)
    alert: UUID | None = None
    reason: str = Field(min_length=1, max_length=400)

    @model_validator(mode="after")
    def check_operation(self) -> "Action":
        if self.operation in {"increase", "reduce", "pause", "resume", "threshold"}:
            if self.node is None:
                raise ValueError("node is required")
        elif self.operation == "set_limit":
            if self.node is None or self.limit_nano is None:
                raise ValueError("node and limit_nano are required")
        elif self.operation.startswith("customer_"):
            if self.customer is None:
                raise ValueError("customer is required")
            if self.operation == "customer_plan" and self.plan is None:
                raise ValueError("plan is required")
            if self.operation == "customer_override" and (
                not self.overrides
                or any(
                    key not in {"day", "week", "month"} or not 0 <= value <= 10**18
                    for key, value in self.overrides.items()
                )
            ):
                raise ValueError("Invalid overrides")
        elif self.alert is None:
            raise ValueError("alert is required")
        return self


async def preview(c: Connection, user: Session, action: Action) -> Row:
    identifier = str(uuid4())
    if action.operation.startswith("customer_"):
        return await _preview_customer(c, user, action, identifier)
    if action.operation.endswith("_alert"):
        return await _preview_alert(c, user, action, identifier)
    if action.node is None:
        raise ManagementError(422, "node is required")
    node = next((n for n in await nodes(c) if n["node_id"] == action.node), None)
    if not node:
        raise ManagementError(404, "Unknown node")
    limit = node["limit_nano"]
    suspended = node["suspended"]
    before: Row = {"limit_nano": limit, "suspended": suspended}
    version = node["version"]
    command: Budget | Policy
    if action.operation == "threshold":
        old = await current(c, "Policy", str(action.node))
        before = old["configuration"] if old else {}
        command = Policy(
            version=old["version"] if old else 0, reason=action.reason, threshold=action.percent
        )
    elif action.operation == "set_limit":
        if action.limit_nano is None:
            raise ManagementError(422, "limit_nano is required")
        escrow = None
        if node["escrow"] == "on":
            escrow = {
                key: node["escrow_" + key]
                for key in ("grant_nano", "exact_threshold_nano", "idle_seconds")
            }
        command = Budget.model_validate(
            {
                "version": version,
                "limit_nano": action.limit_nano,
                "suspended": suspended,
                "escrow": escrow,
                "reason": action.reason,
            }
        )
    else:
        direction = {"increase": 1, "reduce": -1}.get(action.operation, 0)
        new_limit = limit * (100 + direction * action.percent) // 100
        if new_limit > 10**18:
            raise ManagementError(422, "Limit out of range")
        escrow = None
        if node["escrow"] == "on":
            escrow = {
                key: node["escrow_" + key]
                for key in ("grant_nano", "exact_threshold_nano", "idle_seconds")
            }
        command = Budget.model_validate(
            {
                "version": version,
                "limit_nano": new_limit,
                "suspended": {"pause": True, "resume": False}.get(action.operation, suspended),
                "escrow": escrow,
                "reason": action.reason,
            }
        )
    proposal = {
        "id": identifier,
        "actor": user.actor,
        "node": str(action.node),
        "name": node["name"],
        "before": before,
        "after": command.model_dump(mode="json"),
        "version": version,
        "expires": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    await history(
        c,
        user.org,
        user.actor,
        "proposal",
        identifier,
        body=Change(version=0, reason=action.reason),
        data=proposal,
    )
    return proposal


async def _preview_customer(c: Connection, user: Session, action: Action, identifier: str) -> Row:
    if action.customer is None:
        raise ManagementError(422, "customer is required")
    row = await customer_store.lock_customer(c, action.customer)
    if not row:
        raise ManagementError(404, "Unknown customer")
    plan = row["plan_id"]
    if action.operation == "customer_plan":
        if action.plan is None:
            raise ManagementError(422, "plan is required")
        if not await customer_store.plan_exists(c, action.plan):
            raise ManagementError(422, "Unknown plan")
        plan = action.plan
    overrides = dict(row["overrides"])
    if action.operation == "customer_override":
        overrides = dict(action.overrides)
    suspended = row["status"] == "suspended"
    if action.operation == "customer_suspend":
        suspended = True
    elif action.operation == "customer_resume":
        suspended = False
    before = {
        "plan": str(row["plan_id"]),
        "overrides": row["overrides"],
        "suspended": row["status"] == "suspended",
        "timezone": row["timezone"],
    }
    after = {
        "external_id": row["external_id"],
        "plan": str(plan),
        "overrides": overrides,
        "suspended": suspended,
        "timezone": row["timezone"],
        "reason": action.reason,
    }
    proposal = {
        "id": identifier,
        "kind": "customer",
        "actor": user.actor,
        "node": str(row["customer_id"]),
        "name": "customer:" + row["external_id"],
        "before": before,
        "after": after,
        "version": row["version"],
        "expires": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    await history(
        c,
        user.org,
        user.actor,
        "proposal",
        identifier,
        body=Change(version=0, reason=action.reason),
        data=proposal,
    )
    return proposal


async def _preview_alert(c: Connection, user: Session, action: Action, identifier: str) -> Row:
    if action.alert is None:
        raise ManagementError(422, "alert is required")
    if not await alert_store.alert_exists(c, action.alert):
        raise ManagementError(404, "Unknown alert")
    old = await current(c, "alert_state", str(action.alert))
    state = "resolved" if action.operation == "resolve_alert" else "acknowledged"
    proposal = {
        "id": identifier,
        "kind": "alert",
        "actor": user.actor,
        "node": str(action.alert),
        "name": "alert",
        "before": old["configuration"] if old else {"state": "open"},
        "after": {"state": state, "reason": action.reason},
        "version": old["version"] if old else 0,
        "expires": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    await history(
        c,
        user.org,
        user.actor,
        "proposal",
        identifier,
        body=Change(version=0, reason=action.reason),
        data=proposal,
    )
    return proposal


async def approve(c: Connection, user: Session, identifier: UUID) -> None:
    saved = await current(c, "proposal", str(identifier))
    if not saved or saved["configuration"]["actor"] != user.actor:
        raise ManagementError(403, "Unknown proposal")
    data = saved["configuration"]
    if datetime.fromisoformat(data["expires"]) <= datetime.now(UTC):
        raise ManagementError(409, "Expired proposal")
    await history(
        c,
        user.org,
        user.actor,
        "approval",
        str(identifier),
        body=Change(version=0, reason=data["after"]["reason"]),
    )
    if data.get("kind") == "customer":
        change = CustomerChange.model_validate(
            {
                "version": data["version"],
                "reason": data["after"]["reason"],
                "plan": data["after"]["plan"],
                "overrides": data["after"]["overrides"],
                "suspended": data["after"]["suspended"],
                "timezone": data["after"].get("timezone"),
            }
        )
        await customer_store.put_customer(
            c, user.org, user.actor, data["after"]["external_id"], change
        )
    elif data.get("kind") == "alert":
        if not await alert_store.alert_exists(c, UUID(data["node"])):
            raise ManagementError(404, "Unknown alert")
        old = await current(c, "alert_state", data["node"])
        if (old["version"] if old else 0) != data["version"]:
            raise ManagementError(409, "Stale proposal")
        await history(
            c,
            user.org,
            user.actor,
            "alert_state",
            data["node"],
            body=Change(version=data["version"], reason=data["after"]["reason"]),
            data={"state": data["after"]["state"]},
        )
    elif "threshold" in data["after"]:
        node = next((n for n in await nodes(c) if str(n["node_id"]) == data["node"]), None)
        if not node or node["version"] != data["version"]:
            raise ManagementError(409, "Stale proposal")
        await history(
            c,
            user.org,
            user.actor,
            "Policy",
            data["node"],
            body=Policy.model_validate(data["after"]),
        )
    else:
        await change_budget(
            c, user.org, user.actor, UUID(data["node"]), Budget.model_validate(data["after"])
        )
