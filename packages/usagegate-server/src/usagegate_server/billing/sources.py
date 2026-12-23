import csv
import io
import json
from collections.abc import AsyncIterator, Iterable, Iterator
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, Field

# Billing adapters. The caller owns credentials and selects an explicit half-open interval.


class Line(BaseModel, extra="forbid"):
    source_id: str = Field(min_length=1, max_length=256)
    nano: int = Field(ge=-(10**18), le=10**18)
    credit: bool = False


class Connector(Protocol):
    def buckets(
        self, start: datetime, end: datetime, *, usage: bool = False
    ) -> AsyncIterator[dict[str, Any]]: ...


def money(value: str, *, cents: bool = False) -> int:
    scaled = Decimal(value) * (10**7 if cents else 10**9)
    if not scaled.is_finite() or scaled != scaled.to_integral_value():
        raise ValueError("Amount exceeds nanodollar precision")
    return int(scaled)


def read_csv(content: str) -> Iterator[Line]:
    for row in csv.DictReader(io.StringIO(content)):
        if row["currency"].upper() != "USD":
            raise ValueError("USD required")
        yield Line(source_id=row["id"], nano=money(row["amount"]), credit=row["kind"] == "credit")


def google_export(rows: Iterable[dict[str, Any]]) -> Iterator[Line]:
    """Accept BigQuery rows with a stable export key supplied by the extraction query."""
    for row in rows:
        if row["currency"] != "USD":
            raise ValueError("USD required")
        key = row["export_id"]
        yield Line(source_id=key, nano=money(str(row["cost"])))
        for i, item in enumerate(row.get("credits") or []):
            yield Line(source_id=f"{key}/credit/{i}", nano=money(str(item["amount"])), credit=True)


class Reports:
    def __init__(
        self, client: httpx.AsyncClient, provider: Literal["openai", "anthropic"], key: str
    ):
        self.client = client
        self.provider = provider
        self.key = key

    async def buckets(
        self, start: datetime, end: datetime, *, usage: bool = False
    ) -> AsyncIterator[dict[str, Any]]:
        if not start.tzinfo or not end.tzinfo or end <= start:
            raise ValueError("Invalid interval")
        params: dict[str, str | int]
        if self.provider == "openai":
            url = "https://api.openai.com/v1/organization/" + (
                "usage/completions" if usage else "costs"
            )
            params = {"start_time": int(start.timestamp()), "end_time": int(end.timestamp())}
            headers = {"Authorization": "Bearer " + self.key}
        else:
            url = "https://api.anthropic.com/v1/organizations/" + (
                "usage_report/messages" if usage else "cost_report"
            )
            params = {"starting_at": start.isoformat(), "ending_at": end.isoformat()}
            headers = {"x-api-key": self.key, "anthropic-version": "2023-06-01"}
        seen = set()
        while True:
            response = await self.client.get(
                url, params=params, headers=headers, follow_redirects=False
            )
            response.raise_for_status()
            page = json.loads(response.content, parse_float=Decimal)
            for bucket in page["data"]:
                yield bucket
            if not page["has_more"]:
                break
            cursor = page["next_page"]
            if not cursor or cursor in seen:
                raise ValueError("Invalid billing cursor")
            seen.add(cursor)
            params["page"] = cursor

    def cost(self, row: dict[str, Any], source_id: str) -> Line:
        anthropic = self.provider == "anthropic"
        amount = row if anthropic else row["amount"]
        if amount["currency"].upper() != "USD":
            raise ValueError("USD required")
        return Line(
            source_id=source_id,
            nano=money(amount["amount" if anthropic else "value"], cents=anthropic),
        )
