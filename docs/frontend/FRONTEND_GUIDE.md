# Independent client quick start

See [frontend architecture](FRONTEND_ARCHITECTURE.md) for console development, demo and
production build commands (`npm run dev`, `npm run dev:demo`, `npm run build`).

Run from the checkout with Docker Compose. Use the disposable development project only.

```sh
docker compose up -d --build
docker compose exec -T db psql -U postgres -d usagegate_demo -c 'select name,org_id from usagegate.orgs'
docker compose run --rm --no-deps --entrypoint cat init /secret/demo
curl http://localhost:8491/readyz
```

The login is demo. Use the printed organization UUID and generated password.
Do not copy the password into client source or version control. The development database
has a synthetic 90-day history. It is isolated from normal server configuration.
The demo simulates a complete UTC day, including hours later than the host clock.
Use midnight to midnight UTC to reproduce the spike.

Serve the separate client on http://localhost:5173. Use localhost consistently.
Prefer same-origin HTTPS with /v1 proxied to the backend in production.
Use [OpenAPI](openapi.json) for types and [the operation list](API_REFERENCE.md)
for discovery. Do not bind new client code to HTML endpoints or SDK credentials.

Stop with `docker compose down`. For a destructive reset of this demo only, check
the project name usagegate-backend with docker compose ls and run
`docker compose down -v` from this checkout. This removes the demo database and secrets.
Run the startup command again to regenerate both.

Regenerate the specification and inventory with
`uv run python -m usagegate_server.backend.openapi`. The application factory uses an
unopened pool. No running server or secret is needed.

## Backend additions for integration

The [operation examples](examples/operations.json) are keyed by OpenAPI operation ID.
Each entry gives a method, example URL, JSON body or null, status and example response.
Apply the authentication guide separately. Replace fixture IDs, versions, timestamps,
CSRF values and the serialized catalog placeholder with current values. Stream examples
show a single frame. The 58 pre-existing method, path and operation ID combinations are pinned
in the server contract test; the generated contract currently contains 68 non-HTML operations.

- Read and update delivery targets using GET and PUT /v1/notifications/channels.
  Supply a preconfigured target name, enabled flag, reason and current version
  (zero initially). Use /v1/records/deliveries for attempts.
- POST /v1/manage/catalog/{digest}/reject prevents promotion of that digest.
  Switch off an active snapshot through approval of a replacement before rejection.
- PUT /v1/manage/budgets/{node}/name also renames project nodes.
  PUT /v1/manage/budgets/{node}/window requires a node with no counters.
  A fixed window requires seconds and anchor. POST /v1/manage/budgets/{node}/archive
  suspends new admissions and drains escrow. It retains the selector, existing obligations
  and history. The archive record targets node/version. Resume through a subsequent
  versioned budget update and explicitly configure escrow if needed.
- POST /v1/analytics/dimensions accepts a Period. Costs are decimal strings in
  nanodollars before per-attempt settlement rounding. Use overview for posted totals.
- POST /v1/analytics/simulate accepts a period and optional target_model. Omit the model
  to compare cached text reads with ordinary input. The estimate covers at most 2,000
  exactly priced attempts. Check compared_attempts and excluded_attempts. A null
  savings_nano means no comparable attempts. Negative savings mean higher cost.
- /v1/records/admission-metrics reports last-minute database timing in microseconds.
  /v1/records/credential-activity lists attributed admissions, including retries.
  Neither represents full network latency.
- Scoped sessions can browse budgets, counters and analytics within their subtree.
  Scoped administrators can also list requests involving their node. Use node
  filters for aggregate queries. Keep organization-wide data restricted.
- Consume string nanodollars with BigInt for integers or a decimal library for fractions.
  Existing programmatic and management numeric responses retain their wire type.
  Use a lossless JSON parser before coercion on legacy responses with large amounts.
