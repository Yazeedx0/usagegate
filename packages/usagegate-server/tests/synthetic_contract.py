import secrets
from dataclasses import replace
from datetime import datetime, timedelta
from fractions import Fraction

from conftest import Tenant

from usagegate_core.pricing import (
    CatalogLayer,
    EffectivePeriod,
    ModelEntry,
    VerificationStatus,
    builtin_catalog,
    dumps_catalog,
)
from usagegate_server.admission import AdmissionStore
from usagegate_server.auth import Authenticator, Principal, Scope, issue_key
from usagegate_server.management import catalog
from usagegate_server.management.models import Change, Snapshot

# Synthetic contractual rates for integrated billing and console fixtures.


MODELS = [
    ("google", "gemini-2.5-flash"),
    ("google", "gemini-2.5-pro"),
    ("google", "gemini-2.0-flash"),
    ("openai", "gpt-4o"),
    ("openai", "gpt-4o-mini"),
    ("openai", "gpt-4.1"),
    ("anthropic", "claude-3-haiku"),
    ("anthropic", "claude-3-5-sonnet"),
    ("anthropic", "claude-3-sonnet"),
    ("mistral", "mistral-small"),
    ("mistral", "mistral-large"),
    ("mistral", "codestral"),
    ("groq", "llama-3.3-70b-versatile"),
    ("groq", "llama-3.1-8b-instant"),
    ("groq", "openai/gpt-oss-20b"),
]


async def install_contract(store: AdmissionStore, tenant: Tenant, today: datetime) -> Principal:
    base = builtin_catalog()
    rule = next(
        r
        for r in base.rules
        if r.model == "gemini-2.5-flash" and r.dimension == "input.text" and not r.when
    )
    custom = replace(
        rule,
        effective=EffectivePeriod(today - timedelta(days=91)),
        provenance=replace(
            rule.provenance,
            verification=VerificationStatus.ORGANIZATION_OVERRIDE,
            note="Synthetic demonstration contract",
        ),
    )
    contract = replace(
        base,
        layer=CatalogLayer.ORGANIZATION,
        catalog_id="demo",
        organization_id=str(tenant.org_id),
        models=tuple(ModelEntry(provider=p, model=m) for p, m in MODELS),
        rules=tuple(
            replace(
                custom,
                provider=p,
                model=m,
                dimension=d,
                rule_id=f"demo-{i}-{j}",
                nano_per_block=Fraction((300 + i * 15) * 1000000 * factor, 10),
            )
            for i, (p, m) in enumerate(MODELS)
            for j, (d, factor) in enumerate(
                [("input.text", 10), ("input.cache_read.text", 2), ("output.text", 25)]
            )
        ),
        multipliers=(),
    )
    pepper = secrets.token_bytes(32)
    key = await issue_key(store.pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    admin = await Authenticator(store.pool, pepper).authenticate(key.token, Scope.ADMIN)
    report = await catalog.stage(
        pool=store.pool,
        who=admin,
        b=Snapshot(snapshot=dumps_catalog(contract), reason="Synthetic contract"),
    )
    await catalog.activate(
        pool=store.pool, who=admin, digest=report["fingerprint"], b=Change(version=0, reason="Demo")
    )
    return admin
