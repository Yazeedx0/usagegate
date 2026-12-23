# Security policy

UsageGate is a preview. It has had an internal review, not an external security audit.

## Report a problem

Please don't open a public issue. [Report it privately on GitHub](https://github.com/Yazeedx0/usagegate/security/advisories/new) with the version, what an attacker can do, and the steps to reproduce it. Leave out real API keys, prompts and customer data.

Fixes go into the newest release only. There is no bounty programme and no promised response time yet.

## In scope

- Reading or changing another organization's data
- Spending past a budget, or changing the ledger, without the right to do so
- Getting around API key scopes, console sign-in, sessions or CSRF checks
- Leaking API keys, passwords or provider credentials through answers, logs or metrics
- Making the server send requests to internal addresses through alert webhooks

Overspending that the documentation already describes, such as opt-in fail-open or unverified price bounds, is a known limit and not a vulnerability. See [failure semantics](docs/FAILURE_SEMANTICS.md).

## How it is protected

| Area | What the server does |
|---|---|
| Your provider calls | They never pass through UsageGate. It does not receive prompts, completions or provider keys |
| API keys | Random 256-bit secrets with scopes. Only a keyed hash (HMAC-SHA256 with your pepper) is stored |
| Organizations | The organization comes from the credential, never from the request. PostgreSQL row-level security enforces it again |
| Console | Passwords hashed with scrypt, limited sign-in attempts, `Secure` and `HttpOnly` cookies, CSRF tokens, and a content security policy |
| Alert webhooks | Sent over TLS to public addresses only |
| Container | Runs as a user without root rights |

## What you need to do

- Put the server behind a reverse proxy with TLS before anyone reaches it over a network.
- Keep `.env` private, and back up the pepper: without it, no API key works.
- Keep `/metrics` on a private network. It is off by default and has no sign-in of its own.
- Unset `USAGEGATE_BOOTSTRAP_TOKEN` after you create the first administrator.
- Use separate keys with the fewest scopes each service needs, and revoke unused ones.
