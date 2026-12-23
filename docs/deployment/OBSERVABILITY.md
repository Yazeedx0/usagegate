# Observability

## What the server exports today

Only these, and only when `USAGEGATE_METRICS=true`. The `/metrics` endpoints have no
authentication: keep them on a private network. Counters are per process, since its start.

| Metric | Process | Type | Labels |
|---|---|---|---|
| `usagegate_up` | all | gauge | none (always 1: the process answers) |
| `usagegate_build_info` | all | gauge | `version` |
| `usagegate_admissions_total` | API | counter | `decision` = `admitted`, `denied`, `error` |
| `usagegate_admission_duration_seconds` | API | histogram | `outcome` = `admitted`, `denied`, `error`; 1 ms to 2.5 s, measured inside the server |
| `usagegate_ingest_batches_total` | API | counter | `result` = `ok`, `conflict` (409, a spool gap: look into any increase after a restore), `invalid`, `unavailable`, `rejected` (size, scope or concurrency) |
| `usagegate_db_pool_connections` | API | gauge | `state` = `idle`, `in_use`, `waiting` (requests) |
| `usagegate_worker_progress_timestamp_seconds` | worker, operations | gauge | `worker` = `settlement`, `operations`; the last successful pass, or the start |
| `usagegate_worker_passes_total` | worker, operations | counter | `worker`, `result` = `ok`, `failed` |
| `usagegate_worker_items_total` | worker | counter | `worker`; records settled, closed or compacted |

## Health checks

| Process | Address in the container | Unhealthy (503) when |
|---|---|---|
| API | `:8000/readyz` (`/healthz` is liveness only) | the database or its schema is not usable |
| Settlement worker | `:8001/healthz` | no organization was processed successfully for 2 minutes |
| Operations worker | `:8002/healthz` | the same, for 10 minutes: one import may take 3 |

Compose shows the state in `usagegate status` but does not restart an unhealthy container. The
chart's liveness probes do restart it. With `USAGEGATE_ROLE=all-in-one` the container's health is
the API's; the other two ports answer as well. A worker that cannot list the organizations exits,
and its restart policy starts it again.

Logs are the plain text of Python's logging and uvicorn. There is no OpenTelemetry instrumentation.

## Assets in `deploy/observability/`

| File | Purpose |
|---|---|
| `prometheus/usagegate.rules.yml` | Alerts and recording rules on the metrics above, plus kube-state-metrics alerts |
| `prometheus/usagegate.rules.test.yml` | `promtool` unit tests of the alerts |
| `prometheus/prometheus.yml` | Scrape configuration for the Compose stack |
| `grafana/usagegate-overview.json` | Dashboard (targets, versions, admissions by decision, denied share, errors; CPU, memory and restarts from cAdvisor and kube-state-metrics) |
| `compose.observability.yaml` | Prometheus and Grafana for a local stack, bound to 127.0.0.1, with no default Grafana password |
| `otel/collector.yaml` | OpenTelemetry Collector: scrapes `/metrics`, reads Docker container logs, exports to `OTLP_ENDPOINT` (required, no default: nothing leaves the host unless you set it) |
| `otel/collector.local.yaml` | Same metrics pipeline with the debug exporter only |

The chart embeds the same rules and dashboard (`charts/usagegate/files/`); a test keeps the copies
identical and a second test fails if an asset names a metric the server does not export.

Local use:

```bash
# in the stack's .env: USAGEGATE_METRICS=true, then: usagegate up
USAGEGATE_NETWORK=usagegate_default GRAFANA_ADMIN_PASSWORD=<choose one> \
  docker compose -p usagegate-obs -f deploy/observability/compose.observability.yaml up -d
```

## Verified

On a disposable stack (`usagegate init`, API with metrics on): Prometheus 3.5 scraped the API
(`up{job="usagegate"}` = 1), loaded the three rule groups, and returned
`sum by (decision) (rate(usagegate_admissions_total[5m]))` with the admitted rate after 30
calls; Grafana 12.1 provisioned the datasource and the dashboard; the collector (contrib 0.131)
scraped 8 metrics from the same endpoint. `promtool check rules`, `promtool test rules` (four
cases) and `promtool check config` pass; `otelcol validate` passes and refuses the exporting
configuration without `OTLP_ENDPOINT`. Not verified: the log pipeline of the collector against real
Docker log files, the CPU and memory panels (need cAdvisor), and everything on Kubernetes.

## Changes the server needs

These are requests to the server owner. Nothing in the assets above depends on them. Labels are
low-cardinality (no organization, project, key, model or customer values).

| Name | Type | Labels | Buckets / notes |
|---|---|---|---|
| `usagegate_ingest_facts_total` | counter | `result` (`new`, `duplicate`, `orphan`, `quarantined`) | |
| `usagegate_ingest_duration_seconds` | histogram | none | the admission buckets |
| `usagegate_unposted_facts` | gauge | none | facts received and not yet settled; also an oldest-age gauge `usagegate_unposted_facts_oldest_age_seconds` |
| `usagegate_reservations_held` | gauge | none | open reservations; plus `usagegate_uncertain_charges` gauge |
| `usagegate_settlement_lag_seconds` | histogram | none | 0.1, 0.5, 1, 5, 15, 60, 300, 900 |
| `usagegate_db_pool_wait_seconds` | histogram | none | |
| `usagegate_db_errors_total` | counter | `kind` (`serialization`, `deadlock`, `lock_timeout`, `pool_timeout`, `connection`) | |
| `usagegate_financial_audit_findings` | gauge | none | result of the last audit run; replaces the alert that the old chart assumed |
| `usagegate_admission_paused` | gauge | none | organizations currently paused (count), for restore drills |
| `usagegate_failure_policy_exposure_nano` | gauge | `policy` | if the server can state its bounded exposure |

Also requested:

- **Kubernetes scraping of the workers**: the chart's ServiceMonitor covers the API only, so
  `UsageGateWorkerStalled` needs a PodMonitor there. The liveness probes work without it.
- **Structured logs**: `USAGEGATE_LOG_FORMAT=json` with `timestamp`, `level`, `logger`, `message`,
  `request_id` and no request bodies, so that the collector needs no regular expressions.
- **OpenTelemetry**: opt-in export (`OTEL_EXPORTER_OTLP_ENDPOINT` unset means off) of the same
  metrics and of traces for admission and ingestion, with `W3C traceparent` propagation from the SDK.
- **`/metrics` authentication**: a bearer token or a separate listener port, so that the endpoint
  can be scraped without exposing it through the public listener.
