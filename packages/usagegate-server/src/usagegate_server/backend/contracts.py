from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from usagegate_core.capabilities import Capability

# Named wire projections. Additive columns are retained for existing clients.


class Projection(BaseModel, extra="allow"):
    pass


class Capabilities(Projection):
    role: str
    providers: list[Capability]
    failure_policies: list[str]
    client_lease: bool
    metered_model: bool
    unavailable: list[str]
    billing: list[str]


class Totals(Projection):
    requests: int
    accepted: int
    denied: int
    holds: int
    unpriced: int
    confirmed_nano: str
    provisional_nano: str
    uncertain_nano: str
    cost_per_accepted_nano: str | None
    latest_request: datetime | None


class Capacity(Projection):
    node_id: UUID
    parent_id: UUID | None
    version: int
    name: str
    window_kind: str
    suspended: bool
    scope_key: str | None
    window_end: datetime | None
    limit_nano: str
    held_nano: str
    spent_nano: str
    uncertain_nano: str
    escrow_nano: str
    remaining_nano: str
    utilization_percent: str | None


class Overview(Projection):
    as_of: datetime
    current: Totals
    previous: Totals
    capacity: list[Capacity] | None


class Reservation(Projection):
    reservation_id: UUID
    state: str
    provider: str
    model_requested: str
    bound_nano: str
    charged_nano: str
    tags: dict[str, str]
    created_at: datetime


class Attempt(Projection):
    attempt_no: int
    outcome: str | None
    usage: dict[str, Any] | None
    pricing: dict[str, Any] | None


class Transition(Projection):
    seq: int
    to_state: str
    at: datetime


class Journal(Projection):
    journal_id: UUID
    source_kind: str
    source_id: str
    posted_at: datetime


class Posting(Projection):
    journal_id: UUID
    account_id: UUID
    amount_nano: str
    leg: int


class Detail(Projection):
    request: Reservation
    reservation_transitions: list[Transition]
    attempts: list[Attempt]
    journal: list[Journal]
    postings: list[Posting]


class Proposal(Projection):
    id: UUID
    actor: str
    node: UUID
    name: str
    version: int
    before: dict[str, Any]
    after: dict[str, Any]
    expires: datetime


class Decision(Projection):
    state: Literal["pending", "expired", "approved", "rejected"]
    proposal: Proposal


class Job(Projection):
    id: UUID
    kind: str
    actor: str
    status: str
    attempts: int
    updated: datetime
    available: datetime
    result: dict[str, Any] | None


class Cost(Projection):
    provider: str
    model: str
    dimension: str
    units: str | None
    exact_cost_nano: str


class Turn(Projection):
    turn: UUID
    created: datetime
    question: str
    answer: dict[str, Any] | None
    cancelled: bool


class Member(Projection):
    login: str
    role: str
    enabled: bool
    subtree: UUID | None
    version: int


class Candidate(Projection):
    fingerprint: str
    layer: str
    changes: list[tuple[str, str, bool]]
    conflicts: list[str]
    requires_approval: bool


class Reconciliation(Projection):
    certain: int
    provisional: int
    unresolved: int
    delta: int
    adjustment: int
    outcome: str
    zero_candidate: bool
    evidence: dict[str, Any]
    mapping: dict[str, Any]
    journal: str | None
