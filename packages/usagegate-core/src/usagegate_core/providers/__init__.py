from typing import Final

from usagegate_core.capabilities import find_capability
from usagegate_core.providers.adapter import StreamClosedError, UsageAdapter
from usagegate_core.providers.ai_sdk import (
    AiSdkChatCompletions,
    AiSdkGenerateContent,
    AiSdkMessages,
    AiSdkResponses,
)
from usagegate_core.providers.anthropic import Messages
from usagegate_core.providers.gemini import GenerateContent
from usagegate_core.providers.openai import ChatCompletions, Embeddings, Responses
from usagegate_core.report import UsageReport
from usagegate_core.usage import InvalidUsageError, UsageError, UsageRecord, UsageStatus

ADAPTERS: Final[dict[tuple[str, str], type[UsageAdapter]]] = {
    (adapter.PROTOCOL, adapter.API): adapter
    for adapter in (
        ChatCompletions,
        Responses,
        Embeddings,
        Messages,
        GenerateContent,
        AiSdkChatCompletions,
        AiSdkResponses,
        AiSdkMessages,
        AiSdkGenerateContent,
    )
}


def adapter_for(
    protocol: str, api: str, *, provider: str = "", ignored: frozenset[str] = frozenset()
) -> UsageAdapter:
    """What reads the usage of one answer. ``provider`` is the one that is paid, if it is not
    the one that defined the API."""
    found = ADAPTERS.get((protocol, api))
    if found is None:
        raise InvalidUsageError("no adapter for this provider API")
    return found(provider=provider, ignored=ignored)


def normalize(report: UsageReport) -> UsageRecord:
    """What the reported counters mean, and how certain they are.

    Only final counters can be COMPLETE. Counters that were seen on the way, or that come with
    others which nobody can interpret, are lower bounds (PARTIAL). Without usage it is MISSING,
    never zero. Raises :class:`UsageError` for malformed or contradictory counters.
    """
    adapter = ADAPTERS.get((report.protocol, report.api))
    if adapter is None:
        raise InvalidUsageError("no adapter for this provider API")
    stream, usage = report.stream, report.usage
    if usage is None:
        return _missing(report, adapter, "usage unreadable" if report.unreadable else "no usage")
    final = stream is None or (
        stream.ended
        and stream.totals
        and (adapter.SELF_CONTAINED or not (stream.errored or report.unreadable))
    )
    items = dict(report.items)
    leaves = adapter.leaves(usage, items)
    attributes = adapter.attributes(usage, report.service_tier)
    if report.batch:
        attributes["processing"] = "batch"
    known = find_capability(report.provider, report.api)
    ignored = frozenset(report.ignored if known is None else known.ignored_usage_counters)
    unrecognized = adapter.unrecognized(usage, items, ignored)
    notes = list(leaves.notes)
    if not final:
        notes.append("usage is not final: the counters are lower bounds")
    if unrecognized:
        # They may add to any dimension, so everything this API can bill stays open.
        notes.append("unrecognized usage counters: " + ", ".join(unrecognized))
    if report.status not in (None, "completed"):
        notes.append(f"response status: {report.status}")
    complete = final and not unrecognized
    quantities = leaves.quantities()
    return UsageRecord(
        provider=report.provider,
        api=report.api,
        model=report.model,
        status=UsageStatus.COMPLETE if complete else UsageStatus.PARTIAL,
        confirmed=quantities if complete else (),
        lower_bounds=() if complete else tuple((d, q) for d, q in quantities if final or q > 0),
        unknown=() if complete else adapter.DIMENSIONS,
        attributes=frozenset(attributes.items()),
        source="response" if stream is None else f"stream:{'final' if final else 'interrupted'}",
        notes=tuple(notes),
    )


def interpret(report: UsageReport) -> UsageRecord:
    """As :func:`normalize`, but counters that make no sense are missing usage, not an error."""
    try:
        return normalize(report)
    except UsageError as error:
        adapter = ADAPTERS.get((report.protocol, report.api))
        if adapter is None:
            raise
        return _missing(report, adapter, f"{type(error).__name__}: {error}")


def _missing(report: UsageReport, adapter: type[UsageAdapter], reason: str) -> UsageRecord:
    stream = report.stream
    source = "response"
    if stream is not None:
        source = "stream:interrupted" if stream.interrupted else "stream:final"
    return UsageRecord(
        provider=report.provider,
        api=report.api,
        model=report.model,
        status=UsageStatus.MISSING,
        unknown=adapter.DIMENSIONS,
        source=source,
        notes=(reason,),
    )


__all__ = [
    "ADAPTERS",
    "StreamClosedError",
    "UsageAdapter",
    "adapter_for",
    "interpret",
    "normalize",
]
