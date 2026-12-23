import re
from datetime import date, timedelta
from importlib import import_module
from typing import Any

from usagegate_server.billing.sources import Line, money

# Cloud billing clients use operator-selected accounts and workload identity.


def bedrock(client: Any, day: date, account: str) -> list[Line]:
    request: dict[str, Any] = {
        "TimePeriod": {"Start": day.isoformat(), "End": (day + timedelta(days=1)).isoformat()},
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "RECORD_TYPE"}],
        "Filter": {
            "And": [
                {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon Bedrock"]}},
                {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [account]}},
            ]
        },
    }
    lines = []
    seen = set()
    while True:
        page = client.get_cost_and_usage(**request)
        for bucket in page["ResultsByTime"]:
            if bucket["Estimated"] or bucket["TimePeriod"] != request["TimePeriod"]:
                raise ValueError("Incomplete report")
            for group in bucket["Groups"]:
                metric = group["Metrics"]["UnblendedCost"]
                if metric["Unit"] != "USD":
                    raise ValueError("USD required")
                kind = group["Keys"][0]
                lines.append(
                    Line(
                        source_id=kind,
                        nano=money(metric["Amount"]),
                        credit=kind in ("Credit", "Refund", "Discount"),
                    )
                )
        token = page.get("NextPageToken")
        if not token:
            return lines
        if token in seen:
            raise ValueError("Repeated cursor")
        seen.add(token)
        request["NextPageToken"] = token


def bigquery(client: Any, day: date, table: str, project: str, service: str) -> list[Line]:
    if not re.fullmatch(r"[a-z0-9-]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+", table):
        raise ValueError("Invalid export table")
    if not all(re.fullmatch("[a-zA-Z0-9-]+", item) for item in (project, service)):
        raise ValueError("Expected project and service IDs")
    # Identifiers and literals above are restricted to cloud IDs.
    query = f"""SELECT currency, sum(cast(cost as numeric)) gross,
      sum(ifnull((select sum(cast(c.amount as numeric)) from unnest(credits) c),0)) adjustments
      FROM `{table}` WHERE project.id='{project}' AND service.id='{service}'
      AND date(usage_start_time)=date '{day.isoformat()}' group by currency"""  # noqa: S608
    lines = []
    for row in client.query_and_wait(query):
        if row["currency"] != "USD":
            raise ValueError("USD required")
        lines.append(Line(source_id="gross", nano=money(str(row["gross"]))))
        if row["adjustments"]:
            lines.append(
                Line(source_id="credits", nano=money(str(row["adjustments"])), credit=True)
            )
    return lines


def fetch(source: str, day: date, config: dict[str, str]) -> list[Line]:
    if source == "aws":
        client = import_module("boto3").client("ce", region_name="us-east-1")
        return bedrock(client, day, config["account"])
    client = import_module("google.cloud.bigquery").Client(project=config["billing_project"])
    return bigquery(client, day, config["table"], config["project"], config["service"])
