from collections import Counter
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import httpx2
import openai
from sdk_harness import FakeAdmission, spool_facts

from usagegate_core.events import AttemptOutcome, Fact, FactKind
from testing.fake_provider import FakeProvider


def sync_openai(fake: FakeProvider, **options: Any) -> openai.OpenAI:
    http = httpx2.Client(transport=fake.transport(httpx2))
    return openai.OpenAI(api_key="k", http_client=http, **options)


def async_openai(fake: FakeProvider, **options: Any) -> openai.AsyncOpenAI:
    http = httpx2.AsyncClient(transport=fake.async_transport(httpx2))
    return openai.AsyncOpenAI(api_key="k", http_client=http, **options)


def facts(tmp_path: Path, kind: FactKind) -> list[Fact]:
    return [f for f in spool_facts(tmp_path / "spool") if f.kind is kind]


def check_books(tmp_path: Path, fake: FakeProvider, admission: FakeAdmission) -> None:
    """Every request the provider saw is one admitted attempt with its own exact outcome."""
    finished = facts(tmp_path, FactKind.ATTEMPT_FINISHED)
    assert fake.seen, "the framework made no request"
    assert len(finished) == len(fake.seen)
    assert len({f.intent_id for f in finished}) == len(finished)
    assert Counter(f.outcome for f in finished) == {AttemptOutcome.EXACT: len(finished)}
    billed = sum(b.output_tokens for b in fake.billing if b.billed)
    metered = 0
    for fact in finished:
        assert fact.usage is not None
        metered += dict(fact.usage.confirmed)["output.text"]
    assert metered == billed
    assert len(admission.admissions) == len(facts(tmp_path, FactKind.RESERVATION_SETTLED))


def tags_of(tmp_path: Path, name: str) -> Counter[str]:
    settled = facts(tmp_path, FactKind.RESERVATION_SETTLED)
    return Counter(dict(f.tags or ()).get(name, "") for f in settled)


Scope = AbstractContextManager[None]
