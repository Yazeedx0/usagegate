# UsageGate — Pricing Model

Status: **Implemented in M1** (`packages/usagegate-core`); model prefixes, union rules and upstream adapters
**implemented in M2** (§8). Synchronization and approval workflow: M9.
Related: FINANCIAL_INVARIANTS §1, ADR-0004, ADR-0005, ADR-0016.

## 1. Money

| Type | Meaning | Where it is used |
|---|---|---|
| `NanoUSD` | Integer nano-USD (10⁻⁹ USD), signed, constrained to the PostgreSQL `bigint` range | Every stored, compared, or transported amount |
| `ExactNano` | Exact rational nano-USD (`fractions.Fraction`) | Intermediate line items and totals only |
| `RoundedAmount` | `rounded: NanoUSD` + `exact: ExactNano` (+ derived `residue`) | Output of a lossy rounding boundary; nothing is lost |

There are no implicit conversions. `NanoUSD + 1` and `NanoUSD + ExactNano` are type errors.
Constructors reject `float`, `bool`, `Decimal`, and strings.

### Rounding boundaries

| ID | Function | Rule | Guarantee |
|---|---|---|---|
| R-a | `round_hold` | ceil | hold ≥ exact bound; hold − bound < 1 nano |
| R-b | `round_settlement` | half-even, once per settlement | \|residue\| ≤ ½ nano; Σ drift over N settlements ≤ N/2 nano (tight, see B8) |
| R-c | `nano_from_usd` | exact up to 9 fractional USD digits, else half-even | residue returned for storage |
| R-d | `format_usd` | half-even text | display only, never an amount |
| R-e | — | none | policy settlement reuses a stored `NanoUSD` |

Half-even is implemented with integer `divmod` on the fraction's numerator and denominator. It is
symmetric for negative amounts (−2.5 → −2), so reversals and credits round exactly opposite to the
originals.

## 2. Catalog model

```
PriceCatalog (immutable snapshot; fingerprint = sha256 of canonical encoding)
 ├─ layer: builtin | organization (+ organization_id)
 ├─ sources:     SourceRef(source_id, uri, revision, license, retrieved_at, upstream_published_at)
 ├─ models:      ModelEntry(provider, model, aliases, prefixes, patterns, context_window)
 ├─ rules:       PriceRule(provider, model, dimension, when, unit_block, nano_per_block,
 │                         tiers[Tier(above, nano_per_block)], tier_basis, effective, provenance)
 └─ multipliers: Multiplier(name, provider, model|None, when, factor, applies_to, effective, provenance)
Provenance(source_id, verification, effective_basis, verified_against, verified_at, note)
```

- **Billable dimension**: an exclusive usage bucket such as `input.uncached`, `input.cache_read`,
  `output.reasoning`, or `tool.web_search.calls` (DATA_MODEL §1).
- **unit_block**: the number of units a price refers to (10⁶ tokens, 10³ searches, 3600 seconds).
  The price is an exact terminating decimal (M4).
- **Verification**: `upstream_unverified`, `provider_verified` (requires URL + date), or
  `organization_override`.
- **Effective basis**: `provider_announced`, `upstream_declared`, `first_observed`, or `contractual`.

### Validation (construction fails; an ambiguous catalog cannot exist)

1. Rules with the same `(provider, model, dimension, when)` must not have overlapping periods.
2. Rules for the same `(provider, model, dimension)` with overlapping periods must have conditions
   that are **disjoint** (different values for some attribute) or **nested** (strict subset).
   Compatible but incomparable conditions are rejected **unless** rules whose conditions are their
   union cover the overlap (M2). Example: `processing=batch` and `service_tier=priority` may
   coexist only if a `{processing=batch, service_tier=priority}` rule exists for every period in
   which both apply, so that the most specific rule is always unique.
3. A multiplier must not condition on an attribute that a rule in its scope also conditions on.
   This prevents a "batch price" and a "batch discount" from both applying.
4. Multiplier names are unique per scope and period within one catalog.
5. Every rule and multiplier cites a declared source; every priced model is declared.
6. Organization catalogs contain only `organization_override` prices; builtin catalogs never do.
7. Currency is USD.
8. Model names and prefixes are at most 256 characters. Patterns are at most 200 characters and
   must pass a static ReDoS guard: back-references and repeated groups that contain alternation or
   a quantifier (e.g. `(a+)+`, `(a|aa)*`) are rejected. Patterns are always matched in full
   (`fullmatch`) against names of bounded length.

## 3. Pricing algorithm

Input: `BillableUsage` (known non-negative integer quantities per dimension) and `PricingContext`
(provider, model, aware timestamp, attributes such as `service_tier=flex`). Catalogs are a
`CatalogStack`: an optional organization override above the builtin catalog.

1. **Resolve the model.** Exact names and aliases first; then the **longest** matching prefix
   (two different models with an equally long prefix → ambiguous); regex patterns only if nothing
   else matched. More than one distinct candidate → `AmbiguousModelError`. None →
   `UnknownModelError`. Names over 256 characters are rejected without matching.
2. **For each dimension with quantity > 0:**
   1. *Layer ownership.* Walk the layers by precedence. The first layer with **any** rule for the
      dimension that is effective at the request time owns it. Lower layers are not consulted.
      An override therefore replaces a dimension's pricing entirely and never mixes with builtin
      variants.
   2. *Rule.* Among the owning layer's effective rules whose `when ⊆ attributes`, take the most
      specific one. If none matches, the dimension is missing.
   3. *Tier.* `basis = Σ quantities of dimensions in tier_basis`. Select the highest tier with
      `basis > above`. Crossing the threshold reprices **all** units (cliff model, as in
      long-context pricing).
   4. *Multipliers.* For every layer, the active in-scope multipliers whose `when ⊆ attributes`
      apply. A higher layer's active multiplier **replaces** a lower layer's multiplier of the same
      name. Factors multiply exactly, so the order of application cannot matter.
   5. *Line.* `exact = quantity × nano_per_block × Π factors / unit_block`, as one `Fraction`.
3. **Missing dimensions** are collected and raised together as `MissingPriceError`. A missing
   price is never priced at zero.
4. **Total** = exact sum of the lines. Rounding happens only at R-a or R-b, when the caller asks.

### Complexity

Rules are indexed by `(provider, model, dimension)`, so lookup is O(1). Per charge the cost is
**O(D · (R + T + M))** for D priced dimensions, R rules per key (usually 1–4), T tiers (0–2), and M
multipliers per catalog. Catalog validation is O(Σ R²) pairwise checks per key, plus
O(rules × multipliers) for conflict detection. It runs once per snapshot, not per charge.

## 4. Reproducibility

`PricedCharge.record()` produces a `PricingRecord` with:
- the raw quantities and context;
- the catalog references (id, version, **fingerprint**);
- the rule and multiplier IDs per line;
- exact amounts as `"numerator/denominator"` strings;
- the settled integer.

`CatalogStack.reproduce(record)` requires the identical snapshots (by fingerprint). It re-prices
and checks equality field by field. Any difference raises `ReproducibilityError` (M8).

Historical prices are never edited in place. A price change is a new period (or a new snapshot
version), and the old period stays available for old timestamps.

## 5. Snapshot format: the import contract

`usagegate.price-catalog/1` is JSON with a strict schema:
- unknown, missing, or duplicate keys are errors, reported with their JSON path;
- prices and factors are **decimal strings**. A JSON float is rejected before any conversion;
- timestamps must carry an offset;
- an embedded fingerprint is verified.

Every price source must emit this format: upstream adapters, operator files, and organization
overrides.

## 6. Change review and discrepancies

- `diff_catalogs(current, proposed, as_of)` classifies each change. These need **manual approval**:
  - removals;
  - price edits to existing periods;
  - backdated additions;
  - retroactive truncations.

  New periods from `as_of` onward and provenance-only changes can be applied automatically.
- `cross_check(primary, references, at)` reports effective prices that differ, after normalizing to
  nano-USD per single unit, or that are missing in a reference. Agreement never changes
  verification status.

## 7. Failure semantics

| Situation | Behaviour |
|---|---|
| Unknown model | `UnknownModelError` |
| Ambiguous model name | `AmbiguousModelError` (nothing is guessed) |
| Dimension without an effective price (including gaps between periods) | `MissingPriceError` listing all such dimensions |
| Zero quantity | No line, no error (a known zero) |
| Exact total outside int64 at rounding | `MoneyOverflowError` (no wrapping, no truncation) |
| Malformed or ambiguous catalog | `CatalogValidationError` / `SnapshotFormatError` at load time |
| Different snapshot at reproduction | `ReproducibilityError` |

The callers decide the consequence: the hold path refuses admission, and the settlement path
posts to the unpriced suspense account (M5).

### 7.1 Where prices are used

The server is the only place that prices a call. SDKs in TypeScript, Go and Java have no catalog. The
Python SDK depends on this package and uses it only when the application passes `catalog=` or
`profiles=`.

- **Admission.** The server resolves model, tiers, multipliers and every tier the provider may
  execute the request in, once per request class, into a few integer rates
  (`usagegate_core.bounds.envelope`). A bound is then integer arithmetic on the measured sizes,
  rounded up once (R-a). An API that produces output but has no output price has no bound.
- **Offline admission.** The same rates go to SDKs with client leases.
- **Settlement.** Usage is priced at ingest with the exact algorithm of §3 (R-b).

Rates are kept in memory in a bounded cache, keyed by the price revision of the organization. The
revision is checked again in the transaction that reserves or stores a price. If it changed, the
server computes again; an SDK never sees a hold from one revision recorded under another.

## 8. Upstream datasets and the builtin catalog (M2, ADR-0016)

```
catalog/sources.toml          pinned revisions, licences, dates, sha256 of every upstream file
catalog/upstream/<source>/    the pinned files (committed; the build never touches the network)
catalog/reports/*.json        import reports per source + cross-check report
usagegate_core/data/builtin_catalog.json   the generated snapshot shipped in the wheel
NOTICE, usagegate_core/data/NOTICE         upstream MIT attributions
```

- `usagegate-devtools catalog fetch` (network, maintainer-only) downloads a new pinned revision,
  writes `sources.toml` with hashes, and keeps LiteLLM numbers as exact decimal strings.
- `usagegate-devtools catalog build` regenerates every artifact **offline**, refusing any file whose
  sha256 differs from `sources.toml`. `catalog check` (part of `scripts/check`) fails when a
  committed artifact differs from a rebuild, so the shipped catalog is reproducible bit for bit.
- The runtime only loads `builtin_catalog.json` from package resources (`builtin_catalog()`, cached).

### 8.1 genai-prices v3 translation (primary)

Verified against the upstream source at the pinned commit; every rule below has a fixture test and
the differential property test against an independent re-implementation of upstream semantics
(`tests/upstream_oracle.py`) on the real pinned data.

| Upstream semantics | UsageGate translation |
|---|---|
| `match` `equals` / `starts_with` / `contains` / `regex` / `or` | alias / prefix / anchored `.*x.*` pattern / `.*?(?:r).*` pattern (ReDoS-guarded) / union. `and` and unsafe regexes → `unsupported_match`, model not imported |
| Several standard price entries active | the **last** active entry wins |
| Price variants | per variant key the **first** active matching variant wins; variant conditions become `when` attributes |
| Hierarchical, inclusive units (`input_mtok` ⊇ `cache_read_mtok` …) | each exclusive leaf takes the price of its unique deepest priced ancestor; two incomparable priced ancestors → `ambiguous_leaf_price` |
| Unit present in usage but unpriced (charged 0 upstream) | **no rule**: UsageGate raises `MissingPriceError` (U2); keys we cannot map → `unsupported_price_key` |
| Tier applies when `total_input_tokens > start` | `Tier(above=start)`, basis = all input leaves (cliff, same strict inequality) |
| Dated entry (`constraint.start_date`) | `effective_basis = upstream_declared`, start = that date |
| Undated entry | `effective_basis = first_observed`, start = upstream publication date; an undated stretch that was already superseded before publication is not importable → `omitted_unknown_start` |
| Two variants that can both apply | explicit union rules (validation rule 2) — never an invented price |

Only leaves that the M2 usage adapters can emit are imported (`PROVIDER_DIMENSIONS`), which keeps
the catalog small. Every imported rule is `upstream_unverified`.

### 8.2 Reference sources (cross-validation only)

LiteLLM and models.dev are imported into reference catalogs keyed by the primary catalog's model
ids. Incomparable variant families (batch vs. service tier) are split into **per-family partition
catalogs** instead of fabricating union prices. `cross_check()` compares effective prices and
writes `catalog/reports/cross-check.json`. Disagreement is a discrepancy for human review;
agreement never changes verification status.

Each discrepancy is classified by **probable cause**
(`usagegate_core.pricing.upstream.discrepancies`). Causes are derived from catalog evidence
only, and the strongest evidence is checked first:

| Cause | Evidence |
|---|---|
| `reference_lacks_tier` / `primary_lacks_tier` / `tier_schedule_differs` | base prices agree; tier structure differs |
| `reference_matches_scheduled_primary` / `…_superseded_primary` | the reference price equals another effective period of the primary: an effective-date disagreement |
| `primary_inherited_price` | the primary leaf uses a generic ancestor key (provenance note `inherited; model lists no …`); a candidate under-pricing |
| `power_of_ten_ratio` | exact 10ⁿ ratio: a unit-conversion error on one side |
| `model_wide_ratio` | every disagreeing price of the model differs by the same factor |
| `unexplained` | none of the above |

Every discrepancy stays `"status": "unresolved"`. No price is changed, and no majority vote is
taken. A discrepancy is settled only by a provider-verified price or an organization override.

Classification of the pinned revisions (2026-12-20):

| Cause | LiteLLM (152) | models.dev (23) |
|---|---|---|
| reference lacks tier | 134 | 4 |
| reference matches a scheduled primary price | 0 | 19 |
| primary inherited price | 13 | 0 |
| model-wide ratio | 1 | 0 |
| unexplained | 4 | 0 |

The 4 unexplained rows are `gemini-2.5-pro` input, output and cache-read, plus
`gemini-2.5-flash` audio input. Manual inspection: LiteLLM still shows `gemini-2.5-pro`'s undated
pre-2026-12-01 price. The importer cannot date that price, so it omits it
(`omitted_unknown_start`). The catalog itself has no evidence for that cause, so the rows stay
unexplained.

### 8.3 Price-affecting attributes (ADR-0017, invariant U4)

An attribute is priced only explicitly. For every billed dimension, each billing attribute must
meet one of three conditions:
- an effective rule of the **owning layer** names it for the model;
- an applied multiplier names it;
- the attribute registry documents it as **neutral** for that model and dimension.

Anything else raises `MissingPriceError` with structured `unresolved` reasons:
- `unpriced_attribute`;
- `unknown_attribute` (no registry entry);
- `unsupported_attribute` (prepaid capacity);
- `unknown_execution`;
- `no_rule`.

Executed evidence (`PricingContext.attributes`) wins over the request. The request
(`PricingContext.requested`) fills a gap only when its documented outcome is unique. The bound
engine prices every documented outcome of a request. An unpriced or undocumented outcome makes
the quote `PARTIAL`. See ADR-0017 for the registry contents and evidence.
