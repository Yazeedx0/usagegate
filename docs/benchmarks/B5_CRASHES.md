# B5 — Client crash matrix

Executed 2026-12-21 for milestone M6. Script: `packages/usagegate/benchmarks/b5_crashes.py`.
Raw results: [b5_crashes.json](b5_crashes.json).

## Environment

| Item | Value |
|---|---|
| Hardware | Apple M5, 10 cores, 16 GiB RAM |
| OS | macOS 27.3 (arm64) |
| Python | CPython 3.11.18 (uv 0.13.15) |
| PostgreSQL | 17 in Docker 29.10.1 (`pg_harness`, throwaway container) |
| Server | real `usagegate-server serve` process (admission + ingest API) |
| Provider | in-process wire-compatible fake provider, driven by the official `openai` SDK (no paid calls) |
| Runs | 1,000 per checkpoint, 5,000 in total |

## Method

For every run, the parent process forks a child. The child makes one guarded
`chat.completions` call (`gpt-4o-mini`, `max_tokens=64`, bound 70,250 nano) with shipping
disabled, then **SIGKILLs itself** at the checkpoint:

| Checkpoint | Kill point |
|---|---|
| O1–O2 | admission committed; before the dispatch intent |
| O2–O3 | intent fsync'd; before the request is sent |
| O3–O4 | the provider has received and billed the request; before the reply is read |
| O4–O5 | reply received; before the settlement is written |
| O5–O6 | settlement written; before shipping |

The parent plays the successor process. It adopts the orphaned spool
(`Spool.adopt_available`), ships it with the production `Shipper`, runs the production
poster until idle, and compares each reservation's server state with the crash matrix in
FAILURE_SEMANTICS §2.4. It also runs the financial audit after every checkpoint.

The failure model is a **process** crash. The kernel keeps the page cache, so power loss
is not covered. Spool loss is the server sweeper's responsibility (M5) and is out of
scope here.

## Results

| Checkpoint | Expected | Observed | Match | Other exits | Audit differences | Counter after posting | Adopt + ship p50 / p99 / max |
|---|---|---|---|---|---|---|---|
| O1–O2 | RELEASED | RELEASED ×1000 | **100%** | 0 | 0 | held 0, spent 0 | 11.0 / 18.0 / 29.1 ms |
| O2–O3 | HELD | HELD ×1000 | **100%** | 0 | 0 | held 70,250,000 | 10.3 / 13.7 / 36.9 ms |
| O3–O4 | HELD | HELD ×1000 | **100%** | 0 | 0 | held 70,250,000 | 11.8 / 14.0 / 21.3 ms |
| O4–O5 | HELD | HELD ×1000 | **100%** | 0 | 0 | held 70,250,000 | 11.8 / 17.0 / 29.3 ms |
| O5–O6 | SETTLED_EXACT | SETTLED_EXACT ×1000 | **100%** | 0 | 0 | held 0, spent 6,150,000 | 13.4 / 19.1 / 403.4 ms |

What the results show:

- **Every child died by SIGKILL at the intended point.** No run exited early or by
  accident.
- **A crash after the intent never releases the hold.** In the three HELD checkpoints the
  counter holds exactly 1,000 × the bound (70,250 nano). The ledger never records these
  attempts as free. The O3–O4 runs are the case that matters most: the provider billed every
  one of those requests.
- **A crash after the settlement loses nothing.** O5–O6 records exactly 1,000 × the exact
  charge (6,150 nano), the same amount the provider billed.
- **The O5–O6 maximum of 403 ms** is a single outlier in the adoption and shipping step. The
  p99 is 19 ms.

## Defect found by this benchmark

The first full run slowed down progressively. Drained adopted spools, and spools closed
cleanly with nothing open, were never deleted, so every adoption rescanned every earlier
file: O(crashes²). `Spool.retire()` now deletes a spool once all its facts are
acknowledged and no call is open; the database is removed before its lock file, while the
lock is held. A concurrent adopter that listed the file just before it was retired now
skips it cleanly. Regression tests are in
`packages/usagegate-server/tests/test_pipeline.py`. The results above come from the run
after the fix.

This run used the spool **before** `PRAGMA fullfsync` was enabled (see
[B9_OVERHEAD.md](B9_OVERHEAD.md)). That change does not affect these results: a process
crash leaves the kernel's page cache intact, so only power loss depends on F_FULLFSYNC.

## Reproduce

```bash
uv run python packages/usagegate/benchmarks/b5_crashes.py --runs 1000 --out docs/benchmarks/b5_crashes.json
uv run python packages/usagegate/benchmarks/b5_crashes.py --runs 50 --checkpoint O3-O4   # one checkpoint
```
