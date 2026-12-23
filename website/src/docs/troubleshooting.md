---
title: Troubleshooting
summary: Errors and odd numbers, what they mean, and what to do.
---

When an SDK raises one of the errors below, **that attempt was not sent**. An earlier attempt of the same call may have been.

## `BudgetExceeded`

A budget on the call's chain has no room for the bound. The error names the budget.

1. Open **Budgets** in the console and find that budget. Compare its limit with confirmed, held and uncertain money.
2. A large amount of held or uncertain money often explains a budget that looks empty. Held money returns when calls settle. Uncertain money needs evidence. See [uncertain charges](#charges-stay-uncertain).
3. Lower the cost bound of your calls, for example with a smaller output cap, or raise the limit.

## `UnboundedRequest`

UsageGate could not work out the most the call could cost. Usually there is no output cap, or the model has no price.

- Set `max_tokens` (or the provider's equivalent) so the output has a maximum.
- Check **Pricing** in the console for the model. A model with no price cannot be bounded.
- Strict budgets need a **verified** bound. No provider has been verified yet, so strict budgets refuse every call today. Use a non-strict budget until then.

## `EnforcementUnavailable`

The admission server did not answer in time. The SDK failed closed.

1. Run `usagegate doctor` and `usagegate status` on the server host, and check `/readyz`.
2. Look at the server logs with `usagegate logs`.
3. If you need calls to continue during short outages, read [Failure policies](/docs/failure-policies). Client leases keep spending bounded. `fail_open` does not.

## `SpoolUnavailable`

The SDK could not write its record to disk, so it did not send the call.

- Check that the spool directory exists, is writable and has free space.
- Use a local disk. Network file systems do not give reliable locks and flushes, and the SDK warns when it sees one.
- Keep the directory between restarts. If you delete it, the SDK loses the proof that a call was never sent, and the money stays uncertain.

## Go: `UnguardedRequestError`

The request goes to a provider endpoint the Go SDK cannot meter, such as batches, files or token counting. It was not sent. Use `GuardOptions.Unmetered` for requests you choose to leave out, and accept that UsageGate will not see their cost.

## Charges stay uncertain

A call that timed out, was cut off or crashed after sending may have been billed, and UsageGate cannot know. It keeps the bound as uncertain. It does not release the money because time passed.

- If the SDK's spool is intact, the next process that uses the directory ships it, and holds that were provably not sent are released on their own.
- Otherwise, resolve the amount with evidence in **Uncertain Charges** and **Reconciliation**. After the configured period, unresolved amounts are posted as provisional entries. They are shown separately and can be reversed.

## Usage shows as unpriced

The model or the billable item has no price on file. UsageGate counts the requests but does not turn them into dollars. Add a price rule in **Pricing**. The stored usage can then be priced. Prices are versioned, so past results do not change.

## A hold does not go away

A hold is released when its call settles. If the process died, the hold becomes uncertain at its deadline and is handled as above. Check **Requests** for the reservation and its state.

## The server is up but not ready

`/readyz` fails when the database cannot be reached or its schema is not the one the image expects. After an upgrade, check that the `migrate` service finished. `usagegate doctor` prints the schema revision it found.

## Admissions are paused after a restore

That is intended. A restore pauses every organization until its audit passes. Resume with `usagegate restore --resume --actor <name> --note <reason>`.

## Strict budget refuses with `durability_unverified`

The server could not verify that its database keeps acknowledged writes when it fails over. `GET /v1/durability` shows what was verified and what was only attested. Fix the database setup, or record the operator attestation described in the deployment guide.
