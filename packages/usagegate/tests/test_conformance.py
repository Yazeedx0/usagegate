import json
import tempfile
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

import usagegate
from usagegate.admission import AdmissionClient, AdmissionSettings, _admission_body
from usagegate.bounds import quote as quote_bound_sdk
from usagegate.errors import AdmissionRejected, BudgetExceeded, UnboundedRequest
from usagegate.outcomes import classify, inspect_exception
from usagegate.retry import ANTHROPIC, NO_RETRY, OPENAI, Failure, RetryProfile
from usagegate_core.admission import AdmissionError, BoundQuality, MeasuredRequest
from usagegate_core.admission import AdmissionRequest as CoreAdmissionRequest
from usagegate_core.bounds import (
    CostEnvelope,
    RequestShapeError,
    bound_measurement,
    builtin_profiles,
    measure_request,
)
from usagegate_core.events import Fact
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.money import (
    ExactNano,
    MoneyOverflowError,
    NanoUSD,
    format_usd,
    nano_from_usd,
    round_hold,
    round_settlement,
)
from usagegate_core.nonbillable import NonBillableEntry, NonBillableRegistry
from usagegate_core.pricing import (
    BillableUsage,
    CatalogStack,
    MissingPriceError,
    PricingContext,
    SnapshotFormatError,
    UnknownModelError,
    builtin_catalog_for,
    catalog_fingerprint,
    loads_catalog,
)
from usagegate_core.providers import UsageAdapter, adapter_for, interpret, normalize
from usagegate_core.report import ReportFact, StreamEnd, UsageReport
from usagegate_core.usage import (
    InconsistentUsageError,
    InvalidUsageError,
    UsageRecord,
)

# Language-neutral conformance fixtures, executed by the Python SDK runner.
#
# The fixtures under ``contracts/conformance`` are authoritative and shared with the
# TypeScript SDK. Expected values were derived independently (see the conformance README);
# if a runner disagrees, investigate the implementation instead of editing expectations.


CONFORMANCE = Path(__file__).resolve().parents[3] / "contracts" / "conformance"


def fixture(name: str) -> Any:
    return json.loads((CONFORMANCE / name).read_text(encoding="utf-8"))


def _datetime(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def test_manifest() -> None:
    manifest = fixture("manifest.json")
    assert manifest["format"] == "usagegate.conformance/1"
    assert manifest["version"] == 1
    assert manifest["categories"] == [
        "money",
        "pricing",
        "measurements",
        "bounds",
        "envelopes",
        "usage",
        "streaming",
        "ai_sdk",
        "facts",
        "retry",
        "errors",
        "lifecycle",
    ]


def test_money() -> None:
    data = fixture("money.json")
    for item in data["round_settlement"]:
        rounded = round_settlement(ExactNano(Fraction(item["exact"])))
        assert str(rounded.rounded.nanos) == item["rounded"], item["id"]
        assert rounded.residue == Fraction(item["residue"]), item["id"]
    for item in data["round_hold"]:
        assert str(round_hold(ExactNano(Fraction(item["exact"]))).nanos) == item["rounded"]
    for item in data["nano_from_usd"]:
        rounded = nano_from_usd(item["usd"])
        assert str(rounded.rounded.nanos) == item["rounded"]
        assert rounded.residue == Fraction(item["residue"])
    for item in data["format_usd"]:
        assert format_usd(NanoUSD(int(item["nanos"])), item["places"]) == item["text"]
    for item in data["sum_nano"]:
        total = sum(int(value) for value in item["values"])
        assert str(total) == item["total"]
    for item in data["lossless_json"]:
        parsed = json.loads(item["json"])
        assert str(int(parsed[item["field"]])) == item["value"]
    with pytest.raises(MoneyOverflowError):
        NanoUSD(sum(int(value) for value in data["oversized_sum_error"]["values"]))


def test_pricing() -> None:
    catalog_doc = fixture("pricing_catalog.json")
    data = fixture("pricing.json")
    catalog = loads_catalog(json.dumps(catalog_doc))
    assert catalog_fingerprint(catalog) == data["expected_fingerprint"]
    written = data["written_by_hand"]
    digest = written["expected_fingerprint"]
    assert catalog_fingerprint(loads_catalog(json.dumps(written["catalog"]))) == digest
    loads_catalog(json.dumps({**written["catalog"], "fingerprint": digest}))
    with pytest.raises(SnapshotFormatError):
        loads_catalog(json.dumps({**written["catalog"], "fingerprint": "sha256:0"}))
    stack = CatalogStack(catalog)
    for item in data["cases"]:
        context = PricingContext(
            item["provider"],
            item["model"],
            _datetime(item["occurred_at"]),
            frozenset(item["attributes"].items()),
        )
        charge = stack.price(BillableUsage.of(item["quantities"]), context)
        expected = item["expected"]
        assert charge.model == expected["model"], item["id"]
        assert charge.exact_total.value == Fraction(expected["exact"]), item["id"]
        assert str(charge.settlement().rounded.nanos) == expected["settled_nanos"], item["id"]
        assert str(charge.hold().nanos) == expected["hold"], item["id"]
        assert sorted(status.value for status in charge.verification_statuses()) == sorted(
            expected["verifications"]
        ), item["id"]
    for item in data["error_cases"]:
        context = PricingContext(
            item["provider"],
            item["model"],
            _datetime(item["occurred_at"]),
            frozenset(item["attributes"].items()),
        )
        with pytest.raises((MissingPriceError, UnknownModelError)) as caught:
            stack.price(BillableUsage.of(item["quantities"]), context)
        if item["expected_error"]["type"] == "UnknownModelError":
            assert isinstance(caught.value, UnknownModelError)
            continue
        assert isinstance(caught.value, MissingPriceError)
        assert sorted(caught.value.dimensions) == sorted(item["expected_error"]["dimensions"])
        assert sorted({entry.reason.value for entry in caught.value.unresolved}) == sorted(
            item["expected_error"]["reasons"]
        )


PROTOCOLS = {
    "chat.completions": "openai",
    "responses": "openai",
    "embeddings": "openai",
    "messages": "anthropic",
    "generate_content": "google",
}


def _adapter(provider: str, api: str) -> UsageAdapter:
    return adapter_for(PROTOCOLS[api], api, provider=provider)


def _normalize_usage(provider: str, api: str, payload: Any) -> UsageRecord:
    return normalize(_adapter(provider, api).respond(payload))


def _reported(report: UsageReport, expected: dict[str, Any], case: str) -> None:
    """What every SDK has to send. Interpreting it is the server's part."""
    fact = ReportFact(
        report=report, model_requested="m", occurred_at=datetime(2026, 6, 1, tzinfo=UTC), sdk="t 1"
    )
    wire = fact.to_json_dict()
    assert {name: wire[name] for name in expected} == expected, case
    assert "PRIVATE" not in json.dumps(wire), case
    assert ReportFact.from_json_dict(json.loads(json.dumps(wire))) == fact, case


def test_measurements() -> None:
    data = fixture("measurements.json")
    for item in data["cases"]:
        measurement = measure_request(item["provider"], item["api"], item["request"])
        assert measurement.to_json_dict() == item["expected"], item["id"]
        assert measurement.model == item["request"]["model"]
    for item in data["errors"]:
        with pytest.raises(RequestShapeError):
            measure_request(item["provider"], item["api"], item["request"])


def test_envelopes() -> None:
    data = fixture("envelopes.json")
    envelope = CostEnvelope.from_json_dict(data["envelope"])
    identity = {name: data["envelope"][name] for name in ("provider", "api", "model")}

    def measured(measurement: dict[str, Any]) -> RequestMeasurement:
        return RequestMeasurement.from_json_dict(measurement, **identity)

    for item in data["cases"]:
        bound = bound_measurement(envelope, measured(item["measurement"]))
        expected = item["expected"]
        assert str(bound.hold_nano) == expected["bound_nano"], item["id"]
        assert (bound.input_tokens, bound.output_tokens, bound.quality.value, bound.label) == (
            expected["input_tokens"],
            expected["output_tokens"],
            expected["quality"],
            expected["label"],
        ), item["id"]
    for other in data["other_class"]:
        with pytest.raises(ValueError, match="another class"):
            bound_measurement(envelope, measured(other))
    for item in data["usable"]:
        first = measured(data["cases"][0]["measurement"])
        assert envelope.covers(first, _datetime(item["at"])) is item["expected"]
    with pytest.raises(ValueError, match="does not match its id"):
        CostEnvelope.from_json_dict({**data["envelope"], "scale": 5})


def test_ai_sdk() -> None:
    """The middleware that collects these reports is part of the TypeScript SDK."""
    for item in fixture("ai_sdk.json")["cases"]:
        stream, items = item["report"]["stream"], item["report"]["items"]
        given = {**item["report"], "stream": stream and StreamEnd(**stream), "items": ()}
        given["items"] = tuple(items.items())
        report = UsageReport(provider=item["provider"], api=item["api"], **given)
        _reported(report, item["report"], item["id"])
        record, expected = interpret(report), item["expected"]
        assert record.status.value == expected["status"], (item["id"], record.notes)
        assert record.model == expected["model"], item["id"]
        assert dict(record.attributes) == expected["attributes"], item["id"]
        assert dict(record.confirmed) == expected["confirmed"], item["id"]
        assert dict(record.lower_bounds) == expected["lower_bounds"], item["id"]
        assert set(record.unknown) == set(expected["unknown"]), item["id"]


def test_usage() -> None:
    data = fixture("usage.json")
    for item in [*data["cases"], *data["errors"]]:
        report = _adapter(item["provider"], item["api"]).respond(item["payload"])
        _reported(report, item["report"], item["id"])
    for item in data["cases"]:
        record = _normalize_usage(item["provider"], item["api"], item["payload"])
        expected = item["expected"]
        assert record.status.value == expected["status"], item["id"]
        assert record.model == expected["model"], item["id"]
        assert dict(record.attributes) == expected["attributes"], item["id"]
        assert dict(record.confirmed) == expected["confirmed"], item["id"]
        assert dict(record.lower_bounds) == expected["lower_bounds"], item["id"]
        assert sorted(record.unknown) == sorted(expected["unknown"]), item["id"]
    for item in data["errors"]:
        with pytest.raises((InconsistentUsageError, InvalidUsageError)) as caught:
            _normalize_usage(item["provider"], item["api"], item["payload"])
        if item["expected_error"] == "InconsistentUsageError":
            assert isinstance(caught.value, InconsistentUsageError), item["id"]
        else:
            assert isinstance(caught.value, InvalidUsageError), item["id"]


def test_streaming() -> None:
    data = fixture("streaming.json")
    for item in data["cases"]:
        adapter = _adapter(item["provider"], item["api"])
        for event in item["events"]:
            adapter.feed(event)
        report = adapter.report(interrupted=item["interrupted"])
        _reported(report, item["report"], item["id"])
        record = interpret(report)
        expected = item["expected"]
        assert record.status.value == expected["status"], item["id"]
        assert record.model == expected["model"], item["id"]
        assert dict(record.attributes) == expected["attributes"], item["id"]
        assert dict(record.confirmed) == expected["confirmed"], item["id"]
        assert dict(record.lower_bounds) == expected["lower_bounds"], item["id"]
        assert sorted(record.unknown) == sorted(expected["unknown"]), item["id"]


def test_bounds() -> None:
    data = fixture("bounds.json")
    for item in data["cases"]:
        bound = quote_bound_sdk(
            item["provider"],
            item["api"],
            item["request"],
            stack=CatalogStack(builtin_catalog_for(item["provider"])),
            profiles=builtin_profiles(),
            strict=False,
            at=_datetime(item["at"]),
        )
        expected = item["expected"]
        assert str(bound.hold_nano) == expected["hold_nano"], item["id"]
        assert bound.quality.value == expected["quality"], item["id"]
        assert bound.quote is not None
        assert bound.quote.input_tokens_bound == expected["input_tokens_bound"], item["id"]
        assert bound.quote.output_tokens_bound == expected["output_tokens_bound"], item["id"]
        assert bound.model == expected["model_requested"], item["id"]
    for item in data["strict_denied"]:
        with pytest.raises(UnboundedRequest):
            quote_bound_sdk(
                item["provider"],
                item["api"],
                item["request"],
                stack=CatalogStack(builtin_catalog_for(item["provider"])),
                profiles=builtin_profiles(),
                strict=True,
                at=datetime(2026, 12, 21, tzinfo=UTC),
            )
    for item in data["errors"]:
        with pytest.raises(UnboundedRequest) as caught:
            quote_bound_sdk(
                item["provider"],
                item["api"],
                item["request"],
                stack=CatalogStack(builtin_catalog_for(item["provider"])),
                profiles=builtin_profiles(),
                strict=False,
                at=datetime(2026, 12, 21, tzinfo=UTC),
            )
        assert item["expected_reason_contains"] in str(caught.value)


def test_facts() -> None:
    data = fixture("facts.json")
    fact = Fact.from_json_dict(data["attempt_finished"])
    assert fact.to_json_dict() == data["attempt_finished"]
    assert fact.canonical_json() == data["expected_canonical_json"]
    assert fact.payload_hash().hex() == data["expected_payload_hash"]
    assert data["duplicate_delivery"]["event_id"] == str(fact.event_id)
    assert data["duplicate_delivery"]["second_delivery_payload_hash"] == fact.payload_hash().hex()
    for name in ("reservation_settled", "attempt_reported"):
        other = Fact.from_json_dict(data[name]["fact"])
        assert other.canonical_json() == data[name]["expected_canonical_json"]
        assert other.payload_hash().hex() == data[name]["expected_payload_hash"]


def test_retry() -> None:
    data = fixture("retry.json")
    profiles: dict[str, RetryProfile] = {
        "openai": OPENAI,
        "anthropic": ANTHROPIC,
        "no_retry": NO_RETRY,
    }
    for item in data["should_retry"]:
        failure = Failure(
            status=item["status"],
            headers={key.lower(): value for key, value in item["headers"].items()},
            transport=item["transport"],
        )
        assert profiles[item["profile"]].should_retry(failure) is item["expected"]
    for item in data["delays"]:
        failure = Failure(
            status=item["status"],
            headers={key.lower(): value for key, value in item["headers"].items()},
            transport=item["transport"],
        )
        delay = profiles[item["profile"]].delay(item["retries_taken"], failure, item["sample"])
        assert delay == pytest.approx(item["expected"], abs=1e-9)


def _settings() -> AdmissionSettings:
    return AdmissionSettings(
        "http://usagegate.invalid", "test-key", timeout=2.0, request_timeout=2.0
    )


def _request(reservation_id: str) -> CoreAdmissionRequest:
    return CoreAdmissionRequest(
        reservation_id=UUID(reservation_id),
        logical_call_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d"),
        tags={},
        bound_nano=1_000_000_000,
        bound_quality=BoundQuality.PROVISIONAL,
        provider="openai",
        api="chat.completions",
        model="gpt-4o-mini",
        lease_seconds=600,
    )


def test_contract_negotiation() -> None:
    errors: dict[str, type[Exception]] = {
        "UnboundedRequest": UnboundedRequest,
        "AdmissionRejected": AdmissionRejected,
        "IncompatibleServer": usagegate.IncompatibleServer,
    }
    measured = fixture("lifecycle.json")["measured_admission_request"]
    request = MeasuredRequest(
        reservation_id=UUID(measured["reservation_id"]),
        logical_call_id=UUID(measured["logical_call_id"]),
        tags=measured["tags"],
        measurements=tuple(
            RequestMeasurement.from_json_dict(
                m, provider=measured["provider"], api=measured["api"], model=measured["model"]
            )
            for m in measured["measurements"]
        ),
        require_verified=False,
        lease_seconds=measured["lease_seconds"],
        customer=measured["customer"],
    )
    body = _admission_body(request, rates=False)
    assert sorted(body) == sorted(measured["expected_body_keys"])
    assert body["measurements"] == measured["measurements"]
    assert body["tags"] == measured["expected_tags"]
    for item in fixture("errors.json")["contracts"]:
        answer = {"reservation_id": measured["reservation_id"], **item["body"]}
        response = httpx.Response(item["status"], json=answer, headers=item["headers"])
        with httpx.Client(
            base_url="http://usagegate.invalid",
            transport=httpx.MockTransport(lambda _request, found=response: found),
        ) as http:
            client = AdmissionClient(_settings(), http=http)
            if item["status"] == 200:
                # An answer without an amount comes from a server that ignored the measurements.
                # The call notices it, because it then has a reservation to give back.
                bound = client.admit(request).bound_nano
                assert (bound is None) == (item["expected"] == "IncompatibleServer"), item["id"]
                assert bound == item["body"].get("bound_nano"), item["id"]
                continue
            with pytest.raises(usagegate.UsageGateError) as caught:
                client.admit(request)
            assert type(caught.value) is not UnboundedRequest
            assert isinstance(caught.value, errors[item["expected"]]), item["id"]
            refused = isinstance(caught.value, UnboundedRequest)
            assert refused == (item["expected"] == "UnboundedRequest"), item["id"]


def test_errors() -> None:  # noqa: PLR0915 - conformance scenario sequence
    data = fixture("errors.json")
    for item in data["admission_http_errors"]:
        body = item["body"]
        status = item["status"]

        def handler(
            _request: httpx.Request, *, _body: Any = body, _status: int = status
        ) -> httpx.Response:
            return httpx.Response(_status, json=_body)

        http = httpx.Client(
            base_url="http://usagegate.invalid", transport=httpx.MockTransport(handler)
        )
        client = AdmissionClient(_settings(), http=http)
        try:
            with pytest.raises(AdmissionRejected) as caught:
                client.admit(_request("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"))
            rejected = caught.value
            assert rejected.status == item["expected"]["status"], item["id"]
            assert rejected.code == item["expected"]["code"], item["id"]
            assert item["expected"]["message"] in str(rejected), item["id"]
        finally:
            http.close()

    seq = data["admission_retry_sequence"]
    bodies: list[bytes] = []

    def sequence_handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        if len(bodies) == 1:
            return httpx.Response(
                seq["first_status"],
                json={"error": {"code": "unavailable", "message": "retry"}},
                headers=seq["first_headers"],
            )
        return httpx.Response(seq["second_status"], json=seq["response"])

    http = httpx.Client(
        base_url="http://usagegate.invalid", transport=httpx.MockTransport(sequence_handler)
    )
    client = AdmissionClient(_settings(), http=http, sleep=lambda _seconds: None)
    try:
        result = client.admit(_request(seq["response"]["reservation_id"]))
        assert len(bodies) == seq["expected_request_count"]
        assert bodies[0] == bodies[1]
        assert str(result.reservation_id) == seq["response"]["reservation_id"]
        assert result.decision.value == "admitted"
        assert result.replay is True
    finally:
        http.close()

    denied = data["admission_denied"]
    seen: list[dict[str, Any]] = []

    def denied_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        response = dict(denied["body"])
        response["reservation_id"] = body["reservation_id"]
        return httpx.Response(200, json=response)

    http = httpx.Client(
        base_url="http://usagegate.invalid", transport=httpx.MockTransport(denied_handler)
    )
    with tempfile.TemporaryDirectory() as spool:
        ug = usagegate.Client(
            server_url="http://usagegate.invalid",
            api_key="test-key",
            spool_dir=spool,
            ship=False,
            http=http,
        )
        try:
            bound = usagegate.Bound.manual(
                nano=1_000_000_000,
                provider="openai",
                api="chat.completions",
                model="gpt-4o-mini",
            )
            reservation = ug.reserve(bound)
            with pytest.raises(BudgetExceeded) as denied_caught:
                reservation.open()
            denied_error = denied_caught.value
            assert denied_error.node == UUID(denied["expected"]["node"])
            assert denied_error.reason == denied["expected"]["reason"]
            assert denied_error.requested_nano == int(denied["expected"]["requested_nano"])
            assert len(seen) == 1
        finally:
            ug.close()
            http.close()

    for item in data["outcome_classification"]:
        spec = item["error"]
        outcome_error: Exception
        if item["id"] == "pre_connect":
            outcome_error = httpx.ConnectError("connect failed")
        elif item["id"] == "connect_timeout":
            outcome_error = httpx.ConnectTimeout("connect timeout")
        else:
            status = spec.get("status")
            if status is not None:
                cls = type(spec["name"], (Exception,), {})
                created = cls("http failure")
                created_any = cast(Any, created)
                created_any.status_code = status
                if spec.get("error_type") is not None:
                    created_any.body = {"error": {"type": spec["error_type"]}}
                outcome_error = created
            else:
                outcome_error = type(spec["name"], (Exception,), {})("transport failure")
        failure = inspect_exception(outcome_error)
        outcome = classify(
            failure,
            provider="openai",
            api="chat.completions",
            registry=NonBillableRegistry(()),
            at=datetime(2026, 6, 1, tzinfo=UTC),
        )
        assert outcome.value == item["expected"], item["id"]

    reg = data["non_billable_registry"]
    entry_spec = reg["entry"]
    entry = NonBillableEntry(
        provider=entry_spec["provider"],
        api=entry_spec["api"],
        http_status=entry_spec["http_status"],
        error_type=entry_spec["error_type"],
        experiment_ids=tuple(entry_spec["experiment_ids"]),
        verified_at=_datetime(entry_spec["verified_at"]),
        expires_at=_datetime(entry_spec["expires_at"]),
    )
    registry = NonBillableRegistry((entry,))
    cls = type("BadRequestError", (Exception,), {})
    registry_error = cls("bad")
    registry_error_any = cast(Any, registry_error)
    registry_error_any.status_code = entry.http_status
    registry_error_any.body = {"error": {"type": entry.error_type}}
    failure = inspect_exception(registry_error)
    inside = classify(
        failure,
        provider=entry.provider,
        api=entry.api,
        registry=registry,
        at=_datetime(reg["at_inside"]),
    )
    expired = classify(
        failure,
        provider=entry.provider,
        api=entry.api,
        registry=registry,
        at=_datetime(reg["at_expired"]),
    )
    assert inside.value == reg["expected_inside"]
    assert expired.value == reg["expected_expired"]


def test_lifecycle() -> None:
    data = fixture("lifecycle.json")
    identity = data["customer_identity"]
    valid = identity["valid"]
    request = CoreAdmissionRequest(
        reservation_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
        logical_call_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
        tags=valid["tags"],
        bound_nano=1_000_000_000,
        bound_quality=BoundQuality.PROVISIONAL,
        provider="openai",
        api="chat.completions",
        model="gpt-4o-mini",
        lease_seconds=600,
        customer=valid["customer"],
    )
    assert dict(request.tags) == valid["expected_tags"]
    with pytest.raises(AdmissionError, match="conflicts"):
        CoreAdmissionRequest(
            reservation_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
            logical_call_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
            tags=identity["conflicting"]["tags"],
            bound_nano=1_000_000_000,
            bound_quality=BoundQuality.PROVISIONAL,
            provider="openai",
            api="chat.completions",
            model="gpt-4o-mini",
            lease_seconds=600,
            customer=identity["conflicting"]["customer"],
        )
    with pytest.raises(AdmissionError, match="customer"):
        CoreAdmissionRequest(
            reservation_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
            logical_call_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
            tags={},
            bound_nano=1_000_000_000,
            bound_quality=BoundQuality.PROVISIONAL,
            provider="openai",
            api="chat.completions",
            model="gpt-4o-mini",
            lease_seconds=600,
            customer=identity["invalid_customer"]["customer"],
        )
    untouched = CoreAdmissionRequest(
        reservation_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
        logical_call_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e"),
        tags=identity["untouched_tags"]["tags"],
        bound_nano=1_000_000_000,
        bound_quality=BoundQuality.PROVISIONAL,
        provider="openai",
        api="chat.completions",
        model="gpt-4o-mini",
        lease_seconds=600,
    )
    assert dict(untouched.tags) == identity["untouched_tags"]["expected_tags"]

    spec = data["admission_request"]
    request = CoreAdmissionRequest(
        reservation_id=UUID(spec["reservation_id"]),
        logical_call_id=UUID(spec["logical_call_id"]),
        tags=spec["tags"],
        bound_nano=int(spec["bound_nano"]),
        bound_quality=BoundQuality(spec["bound_quality"]),
        provider=spec["provider"],
        api=spec["api"],
        model=spec["model"],
        lease_seconds=int(spec["lease_seconds"]),
        customer=spec["customer"],
    )
    body = _admission_body(request, rates=False)
    assert sorted(body) == sorted(spec["expected_body_keys"])
    assert body["tags"] == spec["expected_tags"]
    assert body["bound_nano"] == 9007199254740993
    assert spec["expected_json_contains"] in json.dumps(body, separators=(",", ":"))
