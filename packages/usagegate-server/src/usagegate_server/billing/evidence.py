from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field

from usagegate_server.billing.sources import Line
from usagegate_server.management.models import Change


class Invoice(Change):
    account: UUID
    day: date
    revision: str = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)
    complete: bool = False
    exclusive: bool = False
    gross_without_discounts: bool = False
    epsilon_nano: int = Field(ge=0, le=10**7, default=0)

    resolve_zero: bool = False
    coverage_attestation: str = Field(default="", max_length=500)

    def unique(self) -> list[Line]:
        rows: dict[str, Line] = {}
        for line in self.lines:
            if rows.setdefault(line.source_id, line) != line:
                raise ValueError("Conflicting duplicate evidence")
        return sorted(rows.values(), key=lambda x: x.source_id)

    def compare(self, certain: int, *, final: bool) -> tuple[str, int, bool]:
        rows = self.unique()
        delta = sum(line.nano for line in rows) - certain
        if not (self.complete and self.exclusive and final):
            return "incomplete", delta, False
        outcome = "matched"
        if abs(delta) > self.epsilon_nano:
            outcome = "provider_higher" if delta > 0 else "provider_lower"
        zero = (
            self.gross_without_discounts
            and 0 <= delta <= self.epsilon_nano
            and all(line.nano >= 0 and not line.credit for line in rows)
        )
        return outcome, delta, zero


class WriteOff(Change):
    expected_uncertain: int = Field(ge=0)
    expected_provisional: int = Field(ge=0)
    confirm_reservation: UUID


class Combined(Change):
    day: date
    revision: str = Field(min_length=1)
    accounts: dict[UUID, list[Line]] = Field(min_length=2, max_length=100)
    coverage_attestation: str = Field(min_length=1, max_length=500)
    complete: Literal[True]
    exclusive: Literal[True]
