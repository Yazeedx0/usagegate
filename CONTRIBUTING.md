# Contributing to UsageGate

Thanks for helping. Small, focused pull requests are the easiest to review. For a larger change, open an issue first so we can agree on the approach.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Docker. Node.js 22.13 or newer is only needed for the console, the TypeScript SDK or the website.

```bash
git clone https://github.com/Yazeedx0/usagegate && cd usagegate
uv sync
scripts/check
```

`scripts/check` runs formatting, linting, strict type checking, the source, invariant and catalog checks, and the tests. `scripts/check 3.11` runs them on one Python version.

Database tests start a throwaway PostgreSQL container. Without Docker they are skipped, so set `USAGEGATE_REQUIRE_POSTGRES=1` to make that a failure.

> [!WARNING]
> If you point the tests at your own server with `USAGEGATE_TEST_ADMIN_DSN`, use a disposable one. They change role passwords for the whole cluster.

| Working on | Folder | Checks |
|---|---|---|
| Server, core or Python SDK | `packages/` | `scripts/check` |
| TypeScript SDK | `sdks/typescript/` | `npm ci && npm run typecheck && npm run build && npx vitest run` |
| Console | `frontend/` | `npm ci && npm run typecheck && npm run lint && npm test` |
| Website | `website/` | See [website/README.md](website/README.md) |

## Code that touches money

These rules are what make the numbers trustworthy. The first four are checked automatically.

1. **No floats.** Money is whole nano-USD, and rates are exact decimals.
2. **The ledger is append-only.** Fix a mistake with a new, linked entry.
3. **Tenant settings live inside the transaction**, never on the session.
4. **Every invariant has a test.** Invariants are listed in `docs/invariants.toml`, and tests claim them with `@pytest.mark.invariant("ID")`.
5. **Unknown usage is not zero.** Record it as unknown.
6. **A timeout is not proof.** Never release a hold for a call that may have been billed.
7. **No database transaction stays open during a provider call.**

A rule that has to be broken needs `# ug: allow[UGxxx] <reason>` on the line.

## Pull requests

- Branch from `development` and open the pull request against it.
- Add a test that fails without your change.
- Update the docs if behaviour changes. If you change an architectural decision, explain why in the pull request and the document that describes it.
- Say what you ran. If you skipped a check, say that too.
- Don't call paid provider APIs in tests. Use the fake provider in `testing/fake_provider`.

## Reporting a bug

Include the version or commit, what you did, what you expected and what happened. Remove API keys, prompts and customer data first.

Report security problems [privately](https://github.com/Yazeedx0/usagegate/security/advisories/new), not in an issue.

Contributions are licensed under [Apache-2.0](LICENSE).
