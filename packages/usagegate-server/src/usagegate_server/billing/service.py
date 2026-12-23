from datetime import UTC, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from usagegate_server.admission import Pool
from usagegate_server.auth import Principal, Scope
from usagegate_server.billing.evidence import Combined, Invoice, WriteOff
from usagegate_server.billing.sources import Line
from usagegate_server.db.management import (
    Connection,
    ManagementError,
    Row,
    admin,
    current,
    history,
)
from usagegate_server.db.reconciliation import (
    adjust,
    discrepancy_alert,
    lock_reservations,
    lock_scope,
    resolve_zero,
    totals,
    write_off,
)


async def resolve(pool: Pool, who: Principal, rid: UUID, command: WriteOff) -> int:
    if rid != command.confirm_reservation:
        raise ManagementError(422, "Confirm the reservation identifier")
    async with admin(pool, who, permission=Scope.RECONCILIATION_ADMIN) as c:
        await write_off(c, rid, command)
        return await history(c, who.org_id, who.key_id, "writeoff", str(rid), body=command)


async def reconcile(
    pool: Pool, who: Principal, invoice: Invoice, *, expected_mapping: Row | None = None
) -> Row:
    async with admin(pool, who, permission=Scope.RECONCILIATION_ADMIN) as c:
        account = await current(c, "Account", str(invoice.account))
        if not account:
            raise ManagementError(404, "Unknown billing account")
        mapping = account["configuration"]
        if expected_mapping is not None and expected_mapping != mapping:
            raise ManagementError(409, "Mapping changed during retrieval")
        return await apply_invoice(c, who, invoice, mapping)


async def combined(pool: Pool, who: Principal, body: Combined) -> Row:
    async with admin(pool, who, permission=Scope.RECONCILIATION_ADMIN) as c:
        max_source = 219
        mappings = {}
        lines = []
        for identifier, items in sorted(body.accounts.items()):
            account = await current(c, "Account", str(identifier))
            if not account or not items:
                raise ManagementError(422, "Each account requires mapping and evidence")
            mappings[str(identifier)] = account["configuration"]
            for item in items:
                if len(item.source_id) > max_source:
                    raise ManagementError(422, "Source ID too long for account prefix")
                lines.append(
                    Line(
                        source_id=f"{identifier}/{item.source_id}",
                        nano=item.nano,
                        credit=item.credit,
                    )
                )
        scopes = {(m["provider"], m["timezone"]) for m in mappings.values()}
        if len(scopes) != 1 or len({m["external_id"] for m in mappings.values()}) != len(mappings):
            raise ManagementError(422, "Distinct accounts in one provider and timezone required")
        provider, timezone = scopes.pop()
        invoice = Invoice(
            account=min(body.accounts), lines=lines, **body.model_dump(exclude={"accounts"})
        )
        mapping = {
            "provider": provider,
            "timezone": timezone,
            "accounts": mappings,
            "delay_hours": max(m["delay_hours"] for m in mappings.values()),
        }
        return await apply_invoice(c, who, invoice, mapping)


async def apply_invoice(c: Connection, who: Principal, invoice: Invoice, mapping: Row) -> Row:
    start = datetime.combine(invoice.day, time(), ZoneInfo(mapping["timezone"]))
    end = start + timedelta(days=1)
    final = datetime.now(UTC) >= end.astimezone(UTC) + timedelta(hours=mapping["delay_hours"])
    target = f"{mapping['provider']}/{invoice.day}"
    await lock_scope(c, who.org_id, "recovery/" + mapping["provider"])
    await lock_scope(c, who.org_id, target)
    if invoice.resolve_zero:
        await lock_reservations(c, mapping["provider"], start, end)
    prior = await current(c, "reconciliation", target)
    last = prior["configuration"] if prior else {}
    observed = await totals(c, mapping["provider"], start, end)
    try:
        outcome, delta, zero = invoice.compare(observed["certain"], final=final)
    except ValueError as exc:
        raise ManagementError(422, "Conflicting evidence") from exc
    if outcome == "incomplete":
        raise ManagementError(409, "Final exclusive provider coverage required")
    evidence = invoice.model_dump(mode="json", exclude={"version", "reason", "lines"})
    if "accounts" in mapping:
        evidence.pop("account")
        evidence["accounts"] = list(mapping["accounts"])
    evidence["lines"] = [x.model_dump() for x in invoice.unique()]
    facts = {
        **observed,
        "evidence": evidence,
        "mapping": mapping,
        "delta": delta,
        "outcome": outcome,
        "zero_candidate": zero,
        "adjustment": delta - observed["provisional"],
    }
    if all(last.get(k) == v for k, v in facts.items()):
        return last
    if last and last["mapping"] != mapping:
        raise ManagementError(409, "Account mapping changed")
    if invoice.resolve_zero:
        if not zero or not invoice.coverage_attestation.strip():
            raise ManagementError(409, "Inconclusive aggregate evidence")
        await resolve_zero(
            c,
            mapping["provider"],
            start,
            end,
            f"{target} v{invoice.version + 1} epsilon {invoice.epsilon_nano}",
        )
        facts.update(await totals(c, mapping["provider"], start, end))
        facts["adjustment"] = delta
    facts["journal"] = await adjust(c, target, start, facts["adjustment"], last)
    await history(c, who.org_id, who.key_id, "reconciliation", target, body=invoice, data=facts)
    if outcome != "matched":
        await discrepancy_alert(c, who.org_id, target, invoice.version + 1, delta)
    return facts
