---
title: Failure policies
summary: What happens when the admission server cannot be reached, and the most you can lose in each case.
---

Every budget has a failure policy. It decides what a call does when the SDK cannot get a decision from the server. The default is `fail_closed`.

| Policy | During an outage | Most you can overspend | Needs |
|---|---|---|---|
| `fail_closed` (default) | No call is sent. | Nothing, because nothing is sent. | Nothing |
| `client_lease` | Calls continue until a lease the process already holds is used up or expires. Then they stop. | Nothing. The lease amount was counted against the budget when it was granted. | Lease terms: an amount, a lifetime and a share of the headroom |
| `fail_open` | Calls continue without any budget check. They are recorded and counted afterwards. | **No finite bound exists.** It grows with the length of the outage, the number of processes and how fast each one spends. UsageGate cannot verify any external limit. | An explicit acknowledgement of unbounded exposure |

"Nothing" assumes the durability conditions listed in [Failure semantics](https://github.com/Yazeedx0/usagegate/blob/development/docs/FAILURE_SEMANTICS.md): for example, a database that does not lose acknowledged writes when it fails over. If those conditions do not hold, the guarantee gets weaker, and `GET /v1/durability` shows which ones the server could verify.

## The strictest policy wins

A call belongs to several budgets. The strictest policy on its chain applies, in this order: `fail_closed`, then `client_lease`, then `fail_open`. One `fail_closed` budget anywhere in the chain makes the whole call fail closed. A strict budget is always `fail_closed` in effect, and `fail_open` is refused on a strict budget and below any strict or fail-closed ancestor.

## Client leases

A lease is a slice of budget reserved in advance for one process. It is spent locally, with a durable record of each debit, so a crash cannot spend it twice.

- Lease terms: an amount, a lifetime of 30 to 86,400 seconds, and a share of the remaining headroom (1 to 100 percent, 50 by default).
- A process without a lease fails closed. New processes started during an outage cannot get one.
- A crashed process leaves its lease unreported. That money becomes uncertain, so it is never spent twice, but it is unavailable until the facts arrive or the uncertain period ends.

## Setting a policy

- **Console:** open **Budgets**, choose a budget and use **Failure policy**. The dialog previews the exposure before you save. Choosing `fail_open` asks you to confirm that the exposure has no finite bound. The **Client Leases** page lists the leases that exist and which budgets are not fail closed.
- **API:** `PUT /v1/manage/budgets/{node}/failure-policy`. For `fail_open`, send `"acknowledge_unbounded_exposure": true`. The [API reference](/docs/api#put-v1-manage-budgets-node-failure-policy) has the fields.
- **SDK:** the client must opt in as well. In Python, pass `client_leases=True` or `fail_open=True`. In TypeScript, pass `clientLeases: true` or `failOpen: true`. The Go SDK has neither: it always fails closed.

A change to a policy bumps the budget's version and reaches a running lease holder at its next renewal. Until then the holder can only use capacity reserved before the change.
