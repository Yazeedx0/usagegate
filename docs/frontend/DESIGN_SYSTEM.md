# UsageGate console design system

The console is an original financial-infrastructure interface. It is intentionally dense,
technical and quiet: the product is about exact accounting, not decoration. Every visual
decision below is implemented in `frontend/src/styles/index.css`, `frontend/src/design/` and
`frontend/src/charts/`.

## Brand and voice

- **Mark:** the UsageGate mark is a meter arc whose filled segment stops at a gate bar. It
  communicates measured capacity held at a limit and works at favicon and sidebar sizes.
- **Voice:** precise, calm, operational. Labels describe recorded facts ("Confirmed spend",
  "Uncertain exposure", "Provisional") instead of marketing language.
- **No fabricated certainty:** unknown values render as `—`, missing metrics say "Not reported",
  and client estimates are labelled E2 evidence, never confirmed charges.

## Color roles

Tokens are role-based CSS custom properties. Components never hardcode raw hex colors. Light and
dark themes are designed separately rather than mechanically inverted.

### Surfaces and text

| Role | Light | Dark | Usage |
|---|---|---|---|
| `--bg-0` | `#f4f5f6` | `#0b0d0e` | Application canvas / sidebar |
| `--bg-1` | `#ffffff` | `#111416` | Panels, dialogs, tables |
| `--bg-2` | `#f9fafa` | `#15191b` | Inset rows / secondary surfaces |
| `--bg-3` | `#eff1f2` | `#1b2023` | Hover / selected / chips |
| `--bg-inset` | `#f1f3f4` | `#0e1112` | Inputs, code blocks |
| `--line` / `--line-strong` | `#e3e6e8` / `#d0d5d8` | `#22282b` / `#2f373b` | Dividers, controls |
| `--fg-1`..`--fg-4` | `#0e1316`..`#9aa3a9` | `#e9edef`..`#545e64` | Primary → quaternary text |

### Accent and status

- **Primary accent:** electric emerald/teal (`--accent` `#00806a` light, `#22d3ae` dark;
  mark `#00a383` / `#00a888`). Used for primary actions, active navigation, focus and selected
  states. It is not sprayed over decorative cards.
- **Financial state palette** (separate from semantic status):
  - confirmed `#00a383` / `#00a888`
  - active holds `#257de0` / `#338ced`
  - provisional `#c98a00` / `#d28e05`
  - uncertain `#d43d7d` / `#e24d8b`
  - unpriced = neutral hatch pattern
- **Semantic status:** `--ok` green, `--warn` amber, `--danger` red, `--info` blue, each with a
  soft tinted background for badges. Status is always paired with text/iconography, never color
  alone.
- Eight categorical series tokens (`--series-1`..`--series-8`) plus a neutral "Other". Chart
  colors are assigned deterministically from the active theme.

## Typography

- **Interface:** Geist Variable, bundled locally through `@fontsource-variable/geist`. Arabic
  glyphs are bundled through `@fontsource-variable/noto-sans-arabic` with unicode-range selection
  so Latin pages do not download Arabic.
- **Identifiers and amounts:** Geist Mono Variable with tabular numbers and slashed zero through
  the `.num` utility (`font-variant-numeric: tabular-nums; font-feature-settings: "tnum","zero"`).
- **Scale:** 11px eyebrow/2xs, 12px xs, 13px sm/body, 14px base, 16px lg, 20px xl, 22px page
  title (620 weight, -0.025em tracking), 38px overview hero figure. Body line-height 1.375;
  Arabic/RTL line-height 1.75.
- **Financial hierarchy:** primary amount 38px/600, KPI values 20px/560, table amounts 12–13px
  mono, secondary metadata 11px muted.

## Spacing, radii, elevation

- 4px base spacing; compact controls are 24–32px high, panel headers 44px, topbar 48px.
- Radii are restrained: 3px xs, 5px sm, 7px md, 10px lg. Most panels use a single 8px/10px border.
- Shadows are reserved for floating surfaces (popovers, dialogs, command palette). Light mode
  uses a soft neutral shadow; dark mode uses subtle inset highlight + deeper shadow.
- Layout: persistent 236px sidebar (56px collapsed), 48px topbar, max content width 1480px
  (1760px for wide analytical pages), responsive padding 16/24/32px.

## Design preview (off by default)

`html[data-design="finance"]` overrides surface, text, financial-state and radius tokens for the Finance
direction. Components keep reading the same roles, so no component has a second version. The default
theme does not set the attribute. The four directions are compared in the Design Lab (`/design-lab`).

## Right-to-left

Use logical utilities (`ms-`, `me-`, `ps-`, `pe-`, `text-start`, `text-end`), never left or right ones.
Numbers and identifiers use `.num`, which keeps them left-to-right inside Arabic text.

## Core components (`frontend/src/design/`)

- `Button`, `IconButton`, `Input`, `Textarea`, `Field`, `Kbd`, `Segmented`, `Skeleton` —
  explicitly styled primitives; no default component-library appearance.
- `Panel`, `Page`, `PageHeader` — structural layout primitives.
- `DataTable` — TanStack Table wrapper with server pagination, column visibility, keyboard row
  navigation, mobile row alternative, dense mode and sticky headers.
- `Money`, `Delta`, `Meter`, `Swatch`, `IdChip`, `KeyValue` — financial formatting and
  state visualization. `Money` always formats from exact BigInt nano-USD and shows all nine
  decimals in a tooltip. `Meter` segments confirmed, provisional, held and uncertain states with
  gaps instead of summing them into one misleading color.
- `Badge`, `StateBadge`, `EvidenceBadge`, `HealthBadge`, `Dot` — semantic status components.
- `Modal`, `Sheet`, `Menu`, `Popover`, `Tip` — Radix UI primitives with custom styling and
  accessible labels/focus behavior.
- `EmptyState`, `ErrorState`, `UnsupportedState` — honest empty/error/capability states.

## Visualization (`frontend/src/charts/`, `features/shared/`)

- Apache ECharts is wrapped in a theme-aware component with local rendering; no CDN assets.
- The overview hero chart supports area/line/bar, breakdown series, previous-period comparison,
  zoom slider, crosshair tooltips, anomaly markers (`> mean + 3σ`), budget annotations and
  click-to-inspect interval selection.
- Analytics adds ranking bars, treemap, stacked trend and weekday/hour heatmap.
- Chart geometry may use a display-only numeric conversion; every number a person reads in
  labels, axes and tooltips is formatted from exact BigInt values.

## Motion

- Motion is purposeful and short: sidebar width 220ms, active-nav indicator layout animation,
  dialog pop 160ms, sheet slide 220ms, agent panel width 220ms, ledger flash 900ms, skeleton
  shimmer 1.6s.
- Easing is `cubic-bezier(0.22, 1, 0.36, 1)`.
- `prefers-reduced-motion: reduce` collapses animation and transition durations to 0.001ms and
  disables skeleton shimmer.

## Accessibility

- Skip-to-content link, semantic landmarks (`header`, `nav`, `main`, `section`), labeled
  controls, visible 2px focus ring (`--focus`), Radix dialog focus traps and Escape handling.
- Keyboard shortcuts: `⌘/Ctrl+K` command palette, `⌘/Ctrl+J` agent panel, `?` shortcut help,
  `G` then page key navigation, `j`/`k` request navigation, `Enter` open row.
- Tables have captions/labels, keyboard row selection and mobile card alternatives.
- Financial status uses text + icon/shape, not color alone. Contrast targets WCAG AA in both
  themes; dim text is reserved for secondary metadata.

## Responsive behavior

- Breakpoints: mobile < 768px, tablet 768–1023px, laptop 1024–1279px, desktop ≥ 1280px.
- Sidebar becomes a focus-trapped drawer below `lg`; dense tables switch to mobile summary rows;
  overview KPI strip reflows from five columns to two; agent panel becomes full-screen sheet on
  small screens; investigation workspace shows conversation full-width with evidence pane on
  wide screens.
- Verified layouts at 375, 768, 1280, 1440 and 1920px.
