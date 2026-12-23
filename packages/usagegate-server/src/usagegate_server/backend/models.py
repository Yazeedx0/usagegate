from datetime import datetime
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, Field, SecretStr, model_validator


class Input(BaseModel, extra="forbid"):
    pass


class Login(Input):
    organization: UUID
    login: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(max_length=512)


class Setup(Input):
    organization: UUID
    organization_name: str | None = Field(default=None, min_length=1, max_length=256)
    login: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=14, max_length=512)


class User(Input):
    login: str = Field(min_length=1, max_length=128)
    password: SecretStr | None = Field(default=None, min_length=14, max_length=512)
    role: Literal["admin", "viewer"]
    subtree: UUID | None = None
    enabled: bool = True
    version: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=500)


class Password(Input):
    current: SecretStr
    replacement: SecretStr = Field(min_length=14, max_length=512)


class Identity(BaseModel):
    organization: UUID
    login: str
    csrf: str
    role: str
    subtree: UUID | None
    session: UUID


class BrowserSession(BaseModel):
    public_id: UUID
    issued: datetime
    seen: datetime


class Period(Input):
    start: AwareDatetime
    end: AwareDatetime
    timezone: str = "UTC"
    node: UUID | None = None
    provider: str | None = None
    model: str | None = None
    tag: str | None = None
    value: str | None = None
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    group: Literal[
        "hour",
        "day",
        "week",
        "month",
        "provider",
        "model",
        "organization",
        "project",
        "customer",
        "agent",
        "feature",
        "endpoint",
        "credential",
        "tag",
        "dimension",
        "retry",
    ] = "day"

    @model_validator(mode="after")
    def check(self) -> "Period":
        max_days = 366
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown timezone") from exc
        if self.end <= self.start or (self.end - self.start).days > max_days:
            raise ValueError("Invalid range")
        if (self.group == "tag" or self.value is not None) and not self.tag:
            raise ValueError("Select a tag")
        return self


class Point(BaseModel):
    label: str | None
    confirmed_nano: str | None
    provisional_nano: str | None = None
    units: str | None = None


class Report(BaseModel):
    as_of: datetime
    points: list[Point]
    coverage: str


class Page(BaseModel):
    items: list[dict[str, Any]]
    offset: int
    more: bool
    total: int | None = None
    next_cursor: str | None = None


SavedViewPage = Literal[
    "requests",
    "analytics",
    "budgets",
    "customers",
    "ledger",
    "reconciliation",
    "credentials",
    "alerts",
    "audit",
]


class SavedViewInput(Input):
    name: str = Field(min_length=1, max_length=80)
    page: SavedViewPage
    query: dict[str, str] = Field(default_factory=dict, max_length=40)
    version: int = Field(default=0, ge=0)


class SavedView(BaseModel):
    view_id: UUID
    name: str
    page: SavedViewPage
    query: dict[str, str]
    version: int
    created_at: datetime
    updated_at: datetime


class SearchResult(BaseModel):
    kind: Literal["request", "customer", "budget"]
    identifier: str
    label: str
    detail: str | None = None
