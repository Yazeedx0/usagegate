# Deployment footprint benchmarks (M11.5)

Method and measurements recorded from actual local runs; never inferred.

## Environment

- Host: macOS arm64 (Apple Silicon), 10 CPUs, 16 GiB RAM, Docker Desktop 29.10.1,
  Docker Compose v5.8.1, PostgreSQL 17.12 container (`postgres:17-alpine`).
- Demo stack: `compose.demo.yaml` with 4 app containers (api, settlement, operations, init
  completed) + PostgreSQL; synthetic 90-day dataset.
- Tool: `packages/usagegate-server/benchmarks/footprint.py` using `docker stats --no-stream`
  and `/readyz` polling; traffic via `usagegate demo traffic --requests 1000 --budget 10`.

## Time to First Budget Enforcement

| Scenario | Observed | Notes |
|---|---|---|
| Cold demo (image build from cache/network, 90-day synthetic seed, migrations, workers, readyz) | **48.7 s** (`usagegate demo` wall time 48.4 s inside command) | `usagegate demo` output on local arm64; below the < 2 min target |
| 1,000-request / $10-budget traffic scenario | **1.8 s total** via CLI (`admitted_in_seconds` 0.518–0.561 s, settle + audit included) | 10 admitted / 990 denied, `financial_audit_differences: 0` |
| Warm `/readyz` latency (20 samples, idle demo stack) | p50 **4.7 ms**, p95 **21.1 ms**, p99 **21.1 ms** | includes HTTP + DB schema check |

Cold time includes Docker layer rebuild when source changed; image pull was not measured
separately in this local run (registries not published).

## Idle footprint (demo stack, after warmup)

| Container | CPU % (cumulative since start) | Memory |
|---|---:|---:|
| api | 0.27% | 89.8 MiB |
| db | 1.58% | 68.3 MiB |
| operations | 0.00% | 66.2 MiB |
| settlement | 0.64% | 80.1 MiB |
| **Total** | **2.49%** | **304.4 MiB** |

Post-traffic sample: total ~4% cumulative CPU, similar memory; `docker stats` cumulative CPU is
an approximation — use longer idle sampling on target hardware for capacity planning.

## Profile table

| Profile | Target CPU | Target RAM | Status |
|---|---|---|---|
| Demo | 1 vCPU | 1 GB | **Measured ~304 MiB idle RAM + ~2.5% CPU on demo stack (laptop)**; 1 vCPU / 1 GB remains a sizing target for constrained hosts |
| Small | 2 vCPU | 2 GB | **Engineering target (benchmark pending)** |
| Medium | 4 vCPU | 8 GB | **Engineering target (benchmark pending)** |
| Production | Workload-dependent | Workload-dependent | Run `testing/bench` load matrix on target hardware; see `docs/benchmarks/` |

Reproduce:

```bash
uv run usagegate demo --dir /tmp/ug-demo --no-open
uv run python packages/usagegate-server/benchmarks/footprint.py \
  --compose-file /tmp/ug-demo/compose.yaml --env-file /tmp/ug-demo/.env \
  --project usagegate-demo --url http://localhost:8491 --samples 20
```

Unmeasured profiles and reference-environment numbers are explicitly pending; do not treat
laptop numbers as production acceptance.

## Empty directory to first budget denial (section 08 run)

Measured with `deploy/verify/time_to_first_denial.py`, which uses only the public command line
tool and the SDK (in-process fake provider, no paid call).

Conditions: Apple Silicon host (10 cores, 16 GiB), Docker Desktop 29.10.1 with 10 CPUs and
7.7 GiB, containers pinned to 3 CPUs (`--cpuset 0-2`), single mode (API, worker, operations,
PostgreSQL 17), image `linux/arm64` already built and `postgres:17-alpine` already local (no pull,
no build), empty target directory, one run.

| Stage | Seconds |
|---|---:|
| `usagegate init` + start + migrations + first organization and budgets | 11.2 |
| Read the service key | 0.25 |
| First admitted call (SDK start included) | 0.51 |
| Second call denied by the project budget (USD 0.0001) | 0.03 |
| **Total from empty directory** | **12.5** |

Not included: building or pulling the images. A cold build of this tree is 56 s with a warm layer
cache for the previous commit (measured earlier in the same session); a cold machine would add the
pull time of both images, which was not measured.

Idle resources of that stack, 20 s after start (`docker stats --no-stream`, one sample):
api 100.6 MiB, worker 68.9 MiB, operations 57.6 MiB, database 56.5 MiB; total 283.6 MiB; CPU
0.15-0.75 % per container. Image size 485 MB.

Operations, same host and pinning, one run each: `usagegate upgrade` from the image of the last
commit to this tree (backup with verification, stop, migrate 0019 to 0021, start, audit) about
40 s; `usagegate rollback` about 38 s; a backup with `--verify` about 1.4 s for a small database.
