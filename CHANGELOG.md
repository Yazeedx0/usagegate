# Changelog

UsageGate is a preview, so any version may change its API or database. Version numbers are those of the Python packages and the server; the TypeScript, Go and Java SDKs, the npm launcher and the Helm chart are at 0.1.0.

## 0.1.1 (not released yet)

### Added
- Health checks for the settlement and operations workers, used by Docker Compose and the Helm chart.
- Prometheus metrics for admissions, ingest, the connection pool and the workers, with an alert for a stalled worker. Turn them on with `USAGEGATE_METRICS=true`.
- A content security policy and related headers on the console.
- Checks that build the Docker, PyPI and npm packages without publishing them.

### Changed
- The TypeScript SDK is now named `usagegate-sdk`. The `@usagegate/sdk` package on npm belongs to another project.

### Fixed
- The server now says that the database is not migrated. Before, it stopped after a 30 second connection timeout that hid the cause.
- Answers sent while the database is unavailable no longer include the driver's message, which could name the host or the database user. The detail is in the server log.
- A setup token with characters outside ASCII is refused with 403 instead of an internal error.
- The npm launcher keeps its `usagegate` command when it is published.

## 0.1.0 (2026-12-23)

First version of the Python packages on PyPI.
