## What and why

<!-- What changes, and what problem does it solve? Link the issue: Fixes #123 -->

## How it was tested

<!-- Commands you ran and their results. Say so if you skipped something. -->

## Checklist

- [ ] The pull request targets `development` and does one thing
- [ ] `scripts/check` passes, or the matching checks for the folder I changed
- [ ] A test fails without this change
- [ ] Docs are updated if behaviour changed
- [ ] No API keys, prompts or customer data in code, logs or screenshots

## Does it touch money, budgets or the ledger?

<!-- If not, write "No" and delete the rest of this section. -->

- Invariants affected (`docs/invariants.toml`):
- What happens if the process crashes halfway:
- What happens if the same request arrives twice:
- [ ] No hold is released without evidence that the call wasn't billed
- [ ] No ledger row is updated or deleted

## Breaking changes or migrations

<!-- Public SDK or API changes, database migrations, upgrade steps. Otherwise "None". -->
