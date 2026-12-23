import argparse
import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from usagegate_core.bounds.profiles import Aspect, builtin_profiles, load_profiles
from usagegate_core.nonbillable import FORMAT as REGISTRY_FORMAT
from usagegate_core.nonbillable import load_registry

# What an E4 run leaves behind, and what may be concluded from it. No
# network access here. An evidence file holds counters, statuses and times only: prompts,
# completions, error messages, request ids and the project id never enter it.
#
#   uv run python packages/usagegate/experiments/evidence.py x1.json --billed billed.json
#
# prints the conclusion and, if it supports one, the profile or registry entry to add. It never
# edits the shipped data: that takes a reviewed commit that also adds the evidence file (gate G3).

FORMAT: Final = "usagegate.e4-evidence/1"
MIN_SAMPLES: Final = 20
"""Fewer observations of one kind support nothing."""
VALID_FOR: Final = timedelta(days=90)
"""Providers change billing without notice, so evidence expires and must be gathered again."""
BILLING_DELAY: Final = timedelta(hours=24)
"""A usage report read earlier than this after the last request may be incomplete."""
APIS: Final = {
    "openai": "chat.completions",
    "anthropic": "messages",
    "google": "generate_content",
}
_CODE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_OK: Final = 200


class EvidenceError(ValueError):
    """The evidence or billing file cannot be used."""


class Outcome(StrEnum):
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True, slots=True, kw_only=True)
class Tokens:
    input: int = 0
    output: int = 0
    """Everything billed as output, reasoning included."""
    reasoning: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class Observation:
    sent_at: str
    status: int | None
    """``None``: no complete response, so nobody knows whether it was billed."""
    error_type: str | None = None
    cap: int
    usage: Tokens | None = None
    text_bytes: int = 0
    messages: int = 0
    tools: int = 0
    events: int = 0
    delivered_bytes: int = 0
    usage_events: tuple[Tokens, ...] = ()
    content_after_usage: bool = False


@dataclass(kw_only=True)
class Evidence:
    experiment: str
    provider: str
    model: str
    started_at: str
    project_ref: str | None
    """A digest: two runs can be compared without naming the project."""
    sdk_versions: dict[str, str]
    observations: list[Observation] = field(default_factory=list)
    findings: dict[str, Any] = field(default_factory=dict)
    format: str = FORMAT

    def dumps(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True) + "\n"

    @property
    def evidence_id(self) -> str:
        digest = hashlib.sha256(self.dumps().encode()).hexdigest()[:12]
        return f"{self.experiment}-{self.provider}-{self.started_at[:10]}-{digest}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Billed:
    """Tokens the provider's usage report shows for the isolated project, over the whole run."""

    input_tokens: int
    output_tokens: int
    retrieved_at: datetime
    source: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Conclusion:
    outcome: Outcome
    statement: str
    rejected: tuple[tuple[int, str], ...] = ()
    """X1/X2: (status, error type) pairs shown never to be billed."""


def project_ref(project: str) -> str:
    return hashlib.sha256(project.encode()).hexdigest()[:12]


def _count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _child(value: object, key: str) -> Mapping[str, Any]:
    found = value.get(key) if isinstance(value, Mapping) else None
    return found if isinstance(found, Mapping) else {}


def tokens(provider: str, payload: object) -> Tokens | None:
    """The usage counters of a response or stream event, or ``None`` if it reports none."""
    if provider == "google":
        usage = _child(payload, "usageMetadata")
        reasoning = _count(usage.get("thoughtsTokenCount"))
        found = Tokens(
            input=_count(usage.get("promptTokenCount")),
            output=_count(usage.get("candidatesTokenCount")) + reasoning,
            reasoning=reasoning,
        )
    elif provider == "openai":
        usage = _child(payload, "usage")
        found = Tokens(
            input=_count(usage.get("prompt_tokens")),
            output=_count(usage.get("completion_tokens")),
            reasoning=_count(_child(usage, "completion_tokens_details").get("reasoning_tokens")),
        )
    else:
        usage = _child(payload, "usage") or _child(_child(payload, "message"), "usage")
        found = Tokens(
            input=sum(
                _count(usage.get(key))
                for key in (
                    "input_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
            ),
            output=_count(usage.get("output_tokens")),
            reasoning=_count(_child(usage, "output_tokens_details").get("thinking_tokens")),
        )
    return found if usage else None


def error_type(payload: object) -> str | None:
    """The error type as the SDK reads it (``outcomes.py``): registry entries must match it."""
    error = _child(payload, "error")
    for key in ("type", "code", "status"):
        value = error.get(key)
        if isinstance(value, str) and value:
            return value if _CODE.fullmatch(value) else None
    return None


# --------------------------------------------------------------------------- conclusions


def conclude(evidence: Evidence, billed: Billed | None = None) -> Conclusion:
    if evidence.experiment in {"X1", "X2"}:
        return _unbilled_errors(evidence, billed)
    if evidence.experiment == "X5":
        return _cancelled_streams(evidence, billed)
    if evidence.experiment == "X7":
        same = evidence.findings.get("default_attempts") == 1
        return Conclusion(
            outcome=Outcome.SUPPORTED if same else Outcome.REFUTED,
            statement=(
                "default client makes exactly one attempt; HttpRetryOptions enable tenacity retries"
                if same
                else "UNEXPECTED: default client retries; derive GenaiTenacity/NO_RETRY again"
            ),
        )
    return {"X3": _output_cap, "X4": _input_bound, "X6": _stream_usage}[evidence.experiment](
        evidence
    )


def _inconclusive(statement: str) -> Conclusion:
    return Conclusion(outcome=Outcome.INCONCLUSIVE, statement=statement)


def _billing_problem(evidence: Evidence, billed: Billed | None) -> str | None:
    if billed is None:
        return "needs the provider's usage report for the isolated project"
    if not evidence.observations:
        return "no observations"
    last = max(datetime.fromisoformat(o.sent_at) for o in evidence.observations)
    if billed.retrieved_at < last + BILLING_DELAY:
        return f"the usage report was read less than {BILLING_DELAY} after the last request"
    return None


def _unknown_exposure(evidence: Evidence) -> str | None:
    if any(o.status is None for o in evidence.observations):
        return "a request without a complete response may have been billed"
    if any(o.status == _OK and o.usage is None for o in evidence.observations):
        return "a successful response reported no usage"
    return None


def _unbilled_errors(evidence: Evidence, billed: Billed | None) -> Conclusion:
    problem = _billing_problem(evidence, billed) or _unknown_exposure(evidence)
    if problem is not None or billed is None:
        return _inconclusive(problem or "")
    used = [o.usage for o in evidence.observations if o.status == _OK and o.usage]
    expected = (sum(t.input for t in used), sum(t.output for t in used))
    actual = (billed.input_tokens, billed.output_tokens)
    if actual[0] > expected[0] or actual[1] > expected[1]:
        return Conclusion(
            outcome=Outcome.REFUTED,
            statement=f"billed (input, output) {actual}, but successes used only {expected}",
        )
    if actual != expected:
        return _inconclusive(f"the usage report is incomplete: {actual} of {expected} tokens")
    groups = Counter(
        (o.status, o.error_type)
        for o in evidence.observations
        if o.status is not None and 400 <= o.status <= 499 and o.error_type  # noqa: PLR2004
    )
    enough = tuple(sorted(group for group, n in groups.items() if n >= MIN_SAMPLES))
    if not enough:
        return _inconclusive(
            f"no (status, error type) was seen {MIN_SAMPLES} times: {dict(groups)}"
        )
    return Conclusion(
        outcome=Outcome.SUPPORTED,
        statement=f"the bill equals the successful requests exactly; not billed: {enough}",
        rejected=enough,
    )


def _output_cap(evidence: Evidence) -> Conclusion:
    seen = [(o, o.usage) for o in evidence.observations if o.status == _OK and o.usage]
    over = max((usage.output - o.cap for o, usage in seen), default=0)
    if over > 0:
        return Conclusion(
            outcome=Outcome.REFUTED, statement=f"output exceeded the cap by {over} tokens"
        )
    if len(seen) < MIN_SAMPLES:
        return _inconclusive(f"{len(seen)} usable responses, {MIN_SAMPLES} needed")
    if not any(usage.output == o.cap for o, usage in seen):
        return _inconclusive("no response reached the cap, so nothing tested it")
    if not any(usage.reasoning for _, usage in seen):
        return _inconclusive("no response used reasoning tokens")
    return Conclusion(
        outcome=Outcome.SUPPORTED,
        statement=f"output with reasoning stayed within the cap in {len(seen)} responses",
    )


def _input_bound(evidence: Evidence) -> Conclusion:
    profile = builtin_profiles().lookup(
        evidence.provider, APIS[evidence.provider], evidence.model, Aspect.TEXT_INPUT
    )
    if profile is None:
        raise EvidenceError(f"{evidence.provider} has no text_input profile")
    seen = [(o, o.usage) for o in evidence.observations if o.status == _OK and o.usage]
    margin = [
        o.text_bytes
        + profile.per_request_tokens
        + profile.per_message_tokens * o.messages
        + profile.per_tool_tokens * o.tools
        - usage.input
        for o, usage in seen
    ]
    if margin and min(margin) < 0:
        return Conclusion(
            outcome=Outcome.REFUTED,
            statement=f"billed input exceeded the bound by {-min(margin)} tokens",
        )
    if len(seen) < MIN_SAMPLES or not any(o.tools for o, _ in seen):
        return _inconclusive(f"{len(seen)} usable responses; {MIN_SAMPLES} needed, some with tools")
    return Conclusion(
        outcome=Outcome.SUPPORTED,
        statement=f"the bound held in {len(seen)} responses; smallest margin {min(margin)} tokens",
    )


def _cancelled_streams(evidence: Evidence, billed: Billed | None) -> Conclusion:
    problem = _billing_problem(evidence, billed)
    if problem is not None or billed is None:
        return _inconclusive(problem or "")
    delivered = sum(o.delivered_bytes for o in evidence.observations)
    limit = sum(o.cap for o in evidence.observations)
    # A token is at least one byte of text, so delivered bytes bound the delivered tokens.
    if billed.output_tokens > delivered:
        return Conclusion(
            outcome=Outcome.SUPPORTED,
            statement=(
                f"output is billed after a disconnect: {billed.output_tokens} tokens billed, at "
                f"most {delivered} delivered, {limit} allowed by the caps"
            ),
        )
    return _inconclusive(
        f"{billed.output_tokens} tokens billed and at most {delivered} delivered: billing after "
        "a disconnect is neither shown nor excluded"
    )


def _stream_usage(evidence: Evidence) -> Conclusion:
    streams = [o for o in evidence.observations if o.status == _OK and o.usage_events]
    if len(streams) < MIN_SAMPLES:
        return _inconclusive(f"{len(streams)} usable streams, {MIN_SAMPLES} needed")
    for stream in streams:
        outputs = [t.output for t in stream.usage_events]
        if outputs != sorted(outputs):
            return Conclusion(
                outcome=Outcome.REFUTED, statement=f"output counters went down: {outputs}"
            )
        if evidence.provider == "openai" and (len(outputs) != 1 or stream.content_after_usage):
            return Conclusion(
                outcome=Outcome.REFUTED, statement="usage was not a single, last event"
            )
    return Conclusion(
        outcome=Outcome.SUPPORTED,
        statement=(
            "usage arrives once, after the content"
            if evidence.provider == "openai"
            else f"output counters are cumulative in {len(streams)} streams; the last one is final"
        ),
    )


# --------------------------------------------------------------------------- proposals


def propose(evidence: Evidence, conclusion: Conclusion) -> dict[str, Any] | None:
    """The data-file entries this evidence supports, checked by the loaders that ship.

    An entry covers only the model that was tested, and expires.
    """
    if conclusion.outcome is not Outcome.SUPPORTED:
        return None
    verified = datetime.fromisoformat(evidence.started_at)
    dates = {
        "experiment_ids": [evidence.evidence_id],
        "verified_at": verified.isoformat(),
        "expires_at": (verified + VALID_FOR).isoformat(),
    }
    api = APIS[evidence.provider]
    if conclusion.rejected:
        entries = [
            {
                "provider": evidence.provider,
                "api": api,
                "http_status": status,
                "error_type": kind,
                **dates,
            }
            for status, kind in conclusion.rejected
        ]
        load_registry(json.dumps({"format": REGISTRY_FORMAT, "entries": entries}))
        return {"non_billable_registry": entries}
    aspect = {"X3": Aspect.OUTPUT_CAP, "X4": Aspect.TEXT_INPUT}.get(evidence.experiment)
    if aspect is None:
        return None
    base = builtin_profiles().lookup(evidence.provider, api, evidence.model, aspect)
    if base is None or not base.doc_refs:
        raise EvidenceError(
            f"{evidence.provider} {aspect.value}: a verified profile also needs doc_refs; add the "
            "provider documentation to the provisional profile first"
        )
    profile: dict[str, Any] = {
        "profile_id": f"{evidence.provider}.{api}.{aspect.value}.{evidence.model}",
        "provider": evidence.provider,
        "api": api,
        "model_prefix": evidence.model,
        "model_versions": [evidence.model],
        "aspect": aspect.value,
        "status": "verified",
        "method": base.method,
        "doc_refs": list(base.doc_refs),
        **dates,
    }
    if aspect is Aspect.OUTPUT_CAP:
        profile["cap_includes_reasoning"] = True
    else:
        for name in ("per_request_tokens", "per_message_tokens", "per_tool_tokens"):
            profile[name] = getattr(base, name)
    load_profiles(json.dumps({"profiles": [profile]}))
    return {"bound_profiles": [profile]}


# --------------------------------------------------------------------------- files


def load(text: str) -> Evidence:
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise EvidenceError(f"expected format {FORMAT}")
    observations = []
    for item in raw.pop("observations"):
        usage = item.pop("usage")
        events = item.pop("usage_events")
        observations.append(
            Observation(
                **item,
                usage=None if usage is None else Tokens(**usage),
                usage_events=tuple(Tokens(**event) for event in events),
            )
        )
    return Evidence(**raw, observations=observations)


def load_billed(text: str) -> Billed:
    raw = json.loads(text)
    try:
        found = Billed(
            input_tokens=raw["input_tokens"],
            output_tokens=raw["output_tokens"],
            retrieved_at=datetime.fromisoformat(raw["retrieved_at"]),
            source=raw["source"],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise EvidenceError(f"malformed usage report: {error}") from error
    if type(found.input_tokens) is not int or type(found.output_tokens) is not int:
        raise EvidenceError("token counts must be integers")
    if found.retrieved_at.tzinfo is None:
        raise EvidenceError("retrieved_at needs a time zone")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Conclude from an E4 evidence file")
    parser.add_argument("evidence", type=Path)
    parser.add_argument(
        "--billed",
        type=Path,
        help="JSON with input_tokens, output_tokens, retrieved_at and source, read from the "
        "provider's usage report for the isolated project",
    )
    args = parser.parse_args(argv)
    evidence = load(args.evidence.read_text("utf-8"))
    conclusion = conclude(
        evidence, load_billed(args.billed.read_text("utf-8")) if args.billed else None
    )
    print(f"{evidence.evidence_id}: {conclusion.outcome.value}: {conclusion.statement}")
    proposal = propose(evidence, conclusion)
    if proposal is not None:
        print(json.dumps(proposal, indent=2))
    return 0 if conclusion.outcome is Outcome.SUPPORTED else 1


if __name__ == "__main__":
    raise SystemExit(main())
