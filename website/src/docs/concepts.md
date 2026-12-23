---
title: How a call is metered
summary: Reserve, send, settle. The money states, and the rules that keep them honest.
---

UsageGate sits next to your LLM calls, not in front of them. Your prompts go straight from your app to the provider. UsageGate only sees metadata: ids, tags, token counts and money.

## The life of one call

A guarded call has four steps. The first two must finish before anything is sent.

1. **Reserve.** The SDK asks the admission server to hold the most the call could cost, called the bound. The server checks every budget the call belongs to and takes the hold in one short database transaction. If any budget has no room, the call is refused and nothing is sent.
2. **Record the intent.** The SDK writes "I am about to send attempt 1" to a local file and flushes it to disk. If the process dies after this point, the record survives.
3. **Send.** The SDK calls the provider directly, with the provider's own client.
4. **Settle.** When the call ends, the SDK records what the provider reported. The hold is replaced by the real cost, and the unused part goes back to the budget.

Settlement is shipped to the server in the background. Until it arrives, the hold keeps the budget safe.

## Money states

Money is never one number. UsageGate keeps these apart, and the console shows them apart.

| State | Meaning | Counts against the budget |
|---|---|---|
| Held | Reserved for a call in flight | Yes, at the bound |
| Confirmed | The provider reported the usage, and it was priced | Yes, at the real cost |
| Uncertain | The call may have been billed, and we do not know | Yes, at the bound |
| Provisional | An uncertain amount that stayed unresolved too long, posted as an entry you can reverse | Yes, shown separately |
| Unpriced | Usage with no price on file | Counted as a number of requests, not as zero dollars |
| Released | Proven not to have been billed | No |

Amounts are integers in nano-USD. One dollar is 1,000,000,000 nano-USD. There is no floating-point arithmetic anywhere in the money path, and values above 2^53 stay exact.

## Rules that keep it honest

- **Unknown is not zero.** A timeout, a cut stream or a crash after sending leaves the call uncertain. It is never recorded as free.
- **Time does not release a hold.** A hold whose call never reported becomes uncertain at its deadline. It is released only with evidence that nothing was sent, for example an intact local record that shows no attempt.
- **Real cost always wins.** If a call costs more than its hold, settlement is still accepted. The overdraft is recorded and an alert is raised. History is never rewritten to hide it.
- **Each attempt has its own hold.** UsageGate owns retries in the supported SDKs, because every retry may be billed. A retry that needs more room asks for it first.
- **A retried request is not a new call.** Asking again with the same reservation id returns the stored decision. Reusing an id with different parameters is a conflict, not a second charge.

## Budgets form a tree

A budget has a limit, a window (for example a calendar month) and a selector that matches call tags. A call belongs to every budget whose selector matches its tags, from the organization down to a customer or an agent. All of them must have room, and the holds are taken together or not at all. A child budget cannot spend what its parent does not have.

A budget marked strict refuses any call whose cost it cannot bound with verified information. See [Failure policies](/docs/failure-policies) for what each budget does when the server cannot be reached.

## Where to read the exact rules

The binding rules are in the repository: [Financial invariants](https://github.com/Yazeedx0/usagegate/blob/development/docs/FINANCIAL_INVARIANTS.md) and [Failure semantics](https://github.com/Yazeedx0/usagegate/blob/development/docs/FAILURE_SEMANTICS.md).
