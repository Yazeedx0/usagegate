from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from usagegate_core.client_leases import MAX_LEASE_TTL_S, MIN_LEASE_TTL_S, FailurePolicy
from usagegate_server.auth import Scope
from usagegate_server.db.budgets import EscrowSettings


class Change(BaseModel, extra="forbid", str_strip_whitespace=True):
    version: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=500)


class Budget(Change):
    limit_nano: int = Field(ge=0, le=10**18)
    suspended: bool = False
    escrow: EscrowSettings | None = None


class Create(Change):
    version: Literal[0] = 0
    name: str
    parent: UUID | None = None
    selector: dict[str, str] = {}
    window: Literal["day", "week", "month", "lifetime", "fixed"] = "month"
    timezone: str = "UTC"
    limit_nano: int = Field(ge=0, le=10**18)
    strict: bool = False
    seconds: int | None = Field(default=None, gt=0)
    anchor: AwareDatetime | None = None


class Credential(Change):
    scopes: set[Scope] = Field(min_length=1)
    subtree: UUID | None = None
    expires: AwareDatetime | None = None
    replaces: str | None = None


class Policy(Change):
    threshold: int = Field(ge=1, le=100)
    failure: Literal["fail_closed"] = "fail_closed"


class LeaseTerms(BaseModel, extra="forbid"):
    """What one SDK process may reserve in advance for one budget chain (ADR-0023)."""

    amount_nano: int = Field(ge=1, le=10**18)
    ttl_seconds: int = Field(ge=MIN_LEASE_TTL_S, le=MAX_LEASE_TTL_S)
    max_percent: int = Field(default=50, ge=1, le=100)
    """Largest share of the remaining budget that all client leases together may hold."""


class FailureRule(BaseModel, extra="forbid"):
    """What calls may do while admission is unavailable. The strictest budget in a chain wins."""

    policy: FailurePolicy
    lease: LeaseTerms | None = None
    acknowledge_unbounded_exposure: bool = False
    """Required for ``fail_open``: UsageGate states no bound for what it can cost."""

    @model_validator(mode="after")
    def matches_policy(self) -> "FailureRule":
        if (self.policy is FailurePolicy.CLIENT_LEASE) != (self.lease is not None):
            raise ValueError("lease terms are required by, and only valid for, client_lease")
        if self.policy is FailurePolicy.FAIL_OPEN and not self.acknowledge_unbounded_exposure:
            raise ValueError("fail_open requires acknowledge_unbounded_exposure")
        return self


class NodePolicy(Change, FailureRule):
    """A new failure policy for one budget."""


class Account(Change):
    provider: str = Field(min_length=1, max_length=100)
    external_id: str = Field(min_length=1, max_length=256)
    timezone: str = "UTC"
    delay_hours: int = Field(ge=0, le=8760)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown timezone") from exc
        return value


class Snapshot(Change):
    version: Literal[0] = 0
    snapshot: str
    references: list[str] = []


class Organization(Change):
    name: str = Field(min_length=1, max_length=256)


class Project(Change):
    name: str = Field(min_length=1, max_length=256)
    limit_nano: int = Field(ge=0, le=10**18)
    parent: UUID | None = None
    version: Literal[0] = 0


class Window(Change):
    window: Literal["day", "week", "month", "lifetime", "fixed"]
    timezone: str = "UTC"
    seconds: int | None = Field(default=None, gt=0)
    anchor: AwareDatetime | None = None


class Rename(Change):
    name: str = Field(min_length=1, max_length=256)


MAX_CUSTOMER_ID_LENGTH = 128
MAX_BULK_CUSTOMERS = 100_000
WindowKind = Literal["day", "week", "month"]


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Unknown timezone") from exc
    return value


class Plan(Change):
    name: str = Field(min_length=1, max_length=256)
    timezone: str = "UTC"
    day_limit_nano: int | None = Field(default=None, ge=0, le=10**18)
    week_limit_nano: int | None = Field(default=None, ge=0, le=10**18)
    month_limit_nano: int | None = Field(default=None, ge=0, le=10**18)
    strict: bool = False
    parent: UUID | None = None
    failure: FailureRule | None = None
    """Failure policy of the customer budgets; omitted keeps the current one (fail_closed)."""

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        return _timezone(value)

    @model_validator(mode="after")
    def has_window(self) -> "Plan":
        if all(
            x is None for x in (self.day_limit_nano, self.week_limit_nano, self.month_limit_nano)
        ):
            raise ValueError("At least one window limit is required")
        if self.strict and self.failure and self.failure.policy is FailurePolicy.FAIL_OPEN:
            raise ValueError("a strict plan cannot fail open")
        return self


class Overrides(BaseModel, extra="forbid"):
    day: int | None = Field(default=None, ge=0, le=10**18)
    week: int | None = Field(default=None, ge=0, le=10**18)
    month: int | None = Field(default=None, ge=0, le=10**18)


class CustomerChange(Change):
    plan: UUID | None = None
    timezone: str | None = None
    overrides: Overrides = Field(default_factory=Overrides)
    suspended: bool = False

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        return _timezone(value) if value is not None else value

    @model_validator(mode="after")
    def create_has_plan(self) -> "CustomerChange":
        if self.version == 0 and self.plan is None:
            raise ValueError("A plan is required when creating a customer")
        return self

    def override_dict(self) -> dict[str, int]:
        return {
            key: value
            for key in ("day", "week", "month")
            if (value := getattr(self.overrides, key)) is not None
        }


class CustomerSeed(BaseModel, extra="forbid"):
    external_id: str = Field(min_length=1, max_length=MAX_CUSTOMER_ID_LENGTH)
    plan: UUID | None = None
    timezone: str | None = None
    overrides: Overrides = Field(default_factory=Overrides)
    suspended: bool = False
    version: int = Field(default=0, ge=0)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        return _timezone(value) if value is not None else value

    def override_dict(self) -> dict[str, int]:
        return {
            key: value
            for key in ("day", "week", "month")
            if (value := getattr(self.overrides, key)) is not None
        }


class BulkCustomers(Change):
    plan: UUID | None = None
    timezone: str | None = None
    suspended: bool = False
    overrides: Overrides = Field(default_factory=Overrides)
    external_ids: list[str] = Field(default_factory=list, max_length=MAX_BULK_CUSTOMERS)
    items: list[CustomerSeed] = Field(default_factory=list, max_length=MAX_BULK_CUSTOMERS)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        return _timezone(value) if value is not None else value

    @model_validator(mode="after")
    def bounded(self) -> "BulkCustomers":
        if bool(self.external_ids) == bool(self.items):
            raise ValueError("Provide either external_ids or items")
        if len(self.external_ids) + len(self.items) > MAX_BULK_CUSTOMERS:
            raise ValueError("At most 100000 customers per batch")
        for item in self.external_ids:
            if not 1 <= len(item) <= MAX_CUSTOMER_ID_LENGTH:
                raise ValueError("Invalid external customer identifier")
        if self.external_ids and self.plan is None:
            raise ValueError("A plan is required for external_ids")
        if len(set(self.external_ids)) != len(self.external_ids):
            raise ValueError("Duplicate external customer identifier")
        if len({item.external_id for item in self.items}) != len(self.items):
            raise ValueError("Duplicate external customer identifier")
        if self.items and any(item.version == 0 and item.plan is None for item in self.items):
            raise ValueError("A plan is required for new customers")
        return self

    def override_dict(self) -> dict[str, int]:
        return {
            key: value
            for key in ("day", "week", "month")
            if (value := getattr(self.overrides, key)) is not None
        }


class Estimate(Change):
    evidence_id: UUID | None = None
    amount_nano: int = Field(ge=0, le=10**18)
    usage: dict[str, object] = Field(default_factory=dict)
    source: str = Field(min_length=1, max_length=100)
    attempt_no: int | None = Field(default=None, ge=1)
    observed_at: AwareDatetime | None = None
