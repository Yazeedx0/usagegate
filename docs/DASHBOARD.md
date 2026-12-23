# Dashboard

## Local demonstration

From the checkout with uv and Docker available, run the following in a terminal.
The harness creates an isolated test database. Unset USAGEGATE_TEST_ADMIN_DSN
to force the disposable Docker cluster. The demo prints a temporary password.
Keep the log private and delete it after the session.

```sh
unset USAGEGATE_TEST_ADMIN_DSN
umask 077
log=$(mktemp)
echo "$log"
PYTHONPATH=packages/usagegate-server/tests uv run python packages/usagegate-server/benchmarks/console_demo.py 2>&1 | tee "$log"
```

Open [the loopback dashboard](http://127.0.0.1:8391/dashboard) in Chrome.
Enter either printed UUID, username demo and the generated password. Select
All projects, FinOps agent, Today. Ask “Why did spending increase?” or
“ليش ارتفعت الفاتورة؟”. The last synthetic day contains a second attempt for
customer-3 in AI Tutor. Its $1.41 cost raises $3.00 to $4.41. A separate expired
hold remains uncertain. Select AI Tutor before reviewing a reduction. Check the
target, supply a reason, confirm and inspect Activity. Use Ctrl-C to stop the demo.

To exercise a disposable demo automatically, pass the printed log path to the
browser benchmark. It updates the selected root limit, so use a fresh demo for
each independent run. Chrome must be installed.

```sh
uv run --with playwright python packages/usagegate-server/benchmarks/console_browser.py "$log"
```

## Access and reporting

The Jinja console uses CSS system themes, a responsive navigation rail, native
forms and SVG. Sessions use Secure, HttpOnly, SameSite Strict cookies with a
server-side SHA-256 identifier hash. Use HTTPS outside loopback. Login CSRF uses
a separate host-only challenge cookie. Authenticated forms use a session secret.
Login attempts are limited to five per account in one minute. Sessions expire after
30 idle minutes or 12 hours. A console_users update deletes existing sessions.
Only trusted full administrators should be provisioned. Database administrators can
revoke a session by deleting its console_sessions row within the correct tenant.
There is currently no user-provisioning UI. The demo creates accounts with fresh salts
and the db.sessions.password_hash helper.

Overview uses one budget node, with daily UTC totals or hourly buckets for Today.
Its previous period has the same count of calendar days. Today may be incomplete.
Remaining, held and uncertain values describe current counters. Template totals
cover instantiated scopes. Other resource lists are organization-wide and show at
most 100 rows. Analytics and the assistant expose the ten largest attribution changes
and a confirmed-spending CSV. Review the [desktop](screenshots/overview.png),
[mobile](screenshots/mobile.png), [agent](screenshots/agent.png) and
[approval](screenshots/approval.png) captures.

## Alerts

The existing worker checks configured thresholds roughly every 30 seconds. The
transactional outbox also receives discrepancies, scheduled import failures and
settlement alerts. db.alerts.deliver processes one pending item for a named channel.
Supply an operator-configured Webhook or Email callable. Webhook accepts public
literal IPs over verified HTTPS, no redirects or environment proxies, and requires
a signing key of at least 32 bytes. Verify X-UsageGate-Signature as the hex
HMAC-SHA256 of the exact body. SMTP uses TLS. Delivery is at least once. Deduplicate
on alert_id. Each channel records success or failure with exponential backoff up to
eight attempts. No external transport is enabled by default.
