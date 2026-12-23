---
title: Architecture
summary: The pieces, how a call moves through them, and why there is only one database.
---

## The pieces

- **Your app and the UsageGate SDK.** The SDK runs inside your process. It reserves, records, sends and settles. It talks to the provider directly.
- **The local spool.** A small SQLite file on the machine's own disk. The SDK writes every fact there and flushes it before it acts on it. A background shipper sends the facts to the server.
- **The admission server.** A stateless API. You can run several replicas behind a load balancer. It receives metadata only: never prompts, completions or provider keys.
- **Workers.** A settlement worker applies shipped facts to the ledger. An operations worker runs alerts, jobs, imports and delivery.
- **PostgreSQL.** The only stateful service. It holds budgets, counters, reservations, the double-entry ledger, prices and sessions.
- **The console.** A web app served by the API (or as its own deployment) for budgets, spend, requests and the ledger.

```text
your app ── SDK ───────────────► AI provider        (prompts and completions)
              │  reserve / settle (metadata)
              ▼
        admission server ──► PostgreSQL ◄── workers
              ▲
 local spool ─┘ facts shipped in the background
```

## Why PostgreSQL only

A call may be sent only after a durable record of its maximum cost exists. That record must be written before sending, so every design pays one database commit on the request path. Putting the counters, reservations and ledger in the same database makes each admission one short transaction, and lets the counters be checked against the sources they are built from. A second store such as Redis would add a second system to run and a second place where money can disagree.

Each admission locks the budget rows of the call's chain in a fixed order, checks them, adds the hold and commits. No transaction is open while a provider call is running.

## When one budget is very busy

Every call under a busy budget locks the same row, so throughput on that row is limited. The design has optional escrow leases: the server hands small slices of a budget to workers, which then decide locally. Escrow is off by default. In the measurements in the [evidence](/evidence) it reduced the 99th percentile for a hot budget, and in a bad configuration it made it worse. Turn it on only after measuring your own load.

## Isolation

Every request is tied to an organization by its credentials. The organization comes from the authenticated key or session, never from a field the caller sends. The database enforces the same boundary, so a bug in application code cannot read another tenant's rows.

## What it does not do

UsageGate is not a gateway, a router, a prompt store or an observability platform. It does not see your traffic and cannot rewrite it. It cannot stop code that never calls it. That kind of spend can only be found later, by reconciling against provider billing.

The full design, with the alternatives that were rejected, is in [ARCHITECTURE.md](https://github.com/Yazeedx0/usagegate/blob/development/docs/ARCHITECTURE.md).
