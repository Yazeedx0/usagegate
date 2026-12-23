# Backup, restore, restore drills and upgrades

Financial state includes budgets, reservations, journal/posting ledger, escrow leases, inbox
facts, customer plans and configuration history. Backups are correctness-critical.

## Create and verify

```bash
usagegate backup --dir /opt/usagegate                 # create (default)
usagegate backup --dir /opt/usagegate --create --verify  # create + ephemeral restore drill
usagegate backup --dir /opt/usagegate --verify           # verify latest manifest
```

Artifacts in `<dir>/backups/`:

- `usagegate-<UTC timestamp>.dump` — `pg_dump -Fc` custom format (`0600`)
- `usagegate-<UTC timestamp>.json` — `usagegate-backup/1` manifest with SHA-256, byte size,
  creation time, schema revision, ledger/journal watermark, spend totals, verification time
- retention pruning keeps the newest `--keep N` (default 14) manifests/dumps
- `restore-<restore_id>.audit.json` — post-restore audit report

`--verify` checks the SHA-256 and byte size, starts an ephemeral PostgreSQL 17 container,
creates roles `usagegate_owner`/`usagegate_app`, restores the dump, runs
`ug_financial_audit` for every organization, verifies journal balance and compares restored
journal count / spent total with the manifest. The temporary container is always removed.

External PostgreSQL requires `USAGEGATE_BACKUP_DSN` (privileged read DSN) in `.env` because the
application/owner roles are constrained by RLS.

## Schedule

Use `deploy/backup/usagegate-backup.service` + `.timer` (systemd) or cron:

```cron
15 2 * * * usagegate backup --dir /opt/usagegate --create --verify
```

Keep at least one verified backup off the host. For point-in-time recovery, enable WAL archiving
using `deploy/postgres/pitr/postgresql.conf` and test recovery to a timestamp in an isolated
instance. The dump/verify flow is a full-snapshot drill; PITR complements it for RPO.

## Restore drill and stale-budget safeguard

```bash
usagegate restore --dir /opt/usagegate backups/usagegate-<timestamp>.json --allow-rewind
usagegate restore --dir /opt/usagegate --status
usagegate restore --dir /opt/usagegate --resume --actor ops --note "restore drill passed"
```

`restore` replaces the database, so it asks for confirmation (type the project name, or pass
`--yes`). It first writes a safety backup of the current database (`prerestore-*`, skip with
`--skip-safety-backup`). It refuses a restore that would rewind spend or ledger counts unless you
pass `--allow-rewind`.

Restore flow:

1. Verify the manifest checksum and size.
2. Compare the live watermark with the backup watermark and show any rewind.
3. Stop `api`, `worker` and `operations`.
4. Restore the dump with ownership preserved, then run migrations to the image head.
5. Pause admissions for **every organization**. Organizations that were already paused before the
   restore are remembered so that `--resume` leaves them paused.
6. Insert an append-only `restore_events` row (backup ID, source revision, backup watermark,
   previous live watermark, actor, note).
7. Run the post-restore financial audit (per-organization `ug_financial_audit` and the balanced
   double-entry check). The report is written to `backups/restore-<id>.audit.json`. A failure
   keeps admissions paused and exits non-zero.
8. Start the services again **with admissions still paused**, so that client spools can deliver
   their facts. `--status` shows how many facts arrived since the restore, how many are not yet
   posted and how many were accepted as orphan settlements.
9. `--resume --actor --note` waits for unposted facts (`--drain-wait`, default 60 s), refuses to
   continue while some are pending (`--allow-pending-facts` overrides), re-runs the audit,
   records who resumed and why, and re-opens admissions.

What is automatic and what the operator owns:

- **Automatic:** the fail-closed pause, the audit gate before resume, the restore event and
  administrative history, checksum verification, the migration to the image head.
- **Operator:** deciding that the data written after the snapshot is accepted or reconciled,
  keeping the `.env` file (see below), and choosing the actor and note.

### What survives, and what does not

A backup holds the database only. Keep `.env` in a separate, protected backup: API keys are hashed
with `USAGEGATE_API_KEY_PEPPER`, so a restored database with a different pepper cannot verify any
existing key.

The recovery point is the time of the backup (or the PITR target). Facts that the server had
already acknowledged after the snapshot, and that the client then removed from its spool, are
gone from both sides. That window is the RPO; the only protection is a shorter backup interval or
PITR.

### Late replay of client spools

SDK spools are local SQLite journals with a gap-free sequence number per spool instance and an
idempotent event ID per fact. Verified on a disposable stack (`deploy/verify/restore_drill.py`):

| Scenario | Result |
|---|---|
| A spool that was never delivered, written after the backup (3 calls) | Accepted once, as orphan settlements (reservation unknown to the restored database; the spend is real and is accounted, flagged `orphan`). |
| The same spool delivered a second time | No change. |
| A spool instance that continued across the backup (some facts acknowledged after the snapshot, then lost) | Accepted. The missing facts are gone, so the server records the range in `spool_gaps` and logs it. Holds whose facts were lost become uncertain at their deadline. |

The server accepts such a gap only if a restore or a failover happened after it last heard from that spool.
Any other gap is still refused with HTTP 409. `usagegate-server failover-report --org <id>` lists the gaps;
the cost of the lost facts is unknown and is not estimated. All three rows passed in the live drill on
2026-12-23 (12 checks, one disposable Compose stack on a laptop).

Keep SDK spool directories. Do not delete or copy live spools.

## Upgrade and rollback

```bash
usagegate upgrade --dir /opt/usagegate --image <pinned-image>
```

1. Pre-flight `doctor` (abort on failures; `--force` overrides).
2. Inspect image migration head vs current schema revision.
3. Create and verify a pre-upgrade backup (abort if it fails unless `--skip-backup`).
4. Pull target image/tag.
5. Run standalone `migrate` job; on failure restore the previous image tag in `.env` and stop
   before serving replicas restart.
6. Roll out updated containers and wait for `/readyz`.
7. Run post-upgrade ledger/audit sanity check.

## Rollback

```bash
usagegate rollback --dir /opt/usagegate            # back to the image recorded by upgrade
usagegate rollback --dir /opt/usagegate --image <pinned-image> --yes
```

`upgrade` records the previous image and schema revision in `.env`. `upgrade` also stops the
serving processes before it migrates, and starts the old image again if the migration fails.

`rollback` takes a verified backup, then runs the schema downgrade from the **newer** image
(which knows the migrations to undo), switches the image, starts the stack and audits. Downgrades
refuse to discard financial state: if the database holds client leases, offline calls, budgets
with a failure policy other than `fail_closed`, or archived identities (retention), the downgrade
stops with an error that names the cause, nothing is changed and the current image keeps
running. In that case restore the pre-upgrade backup instead (with the audit and resume flow
above); facts written since then follow the late replay rules above.

An old image never serves a newer schema: readiness fails closed until the schema matches the
image.
