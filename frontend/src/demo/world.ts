// Development-only synthetic financial world. Every screen in demo mode is computed from these
// columns, so totals agree across Overview, Analytics, Budgets, Requests and the Ledger.
// Nothing here is imported by the production (live) build.

import { FLASH_OLD_INPUT, MODELS, MODEL_INDEX, PRICE_CHANGE_DAYS_AGO } from "./catalog";
import { between, demoId, mulberry32, pick } from "./rng";

export const DAY_MS = 86_400_000;

export const STATES = [
  "SETTLED_EXACT",
  "DENIED",
  "UNCERTAIN",
  "PROVISIONAL",
  "HELD",
  "PARTIAL",
  "SETTLED_RESOLVED",
] as const;
export type DemoState = (typeof STATES)[number];
const S = Object.fromEntries(STATES.map((s, i) => [s, i])) as Record<DemoState, number>;

export interface ProjectSpec {
  name: string;
  base: number;
  weekend: number;
  growth: number;
  models: [string, number][];
  customers: [string, number][];
  features: string[];
  agent: string | null;
  context: [number, number];
  output: [number, number];
}

export interface OrgSpec {
  id: string;
  name: string;
  seed: number;
  scale: number;
  projects: ProjectSpec[];
  rootLimitUsd: bigint;
  projectLimitsUsd: Record<string, bigint>;
  strictProjects: string[];
  spike: boolean;
}

export const NORTHWIND: OrgSpec = {
  id: "5f1c2a90-7d3e-4b8a-9c11-2e6f0b4d8a21",
  name: "Northwind Labs",
  seed: 47,
  scale: 1,
  rootLimitUsd: 3_000n,
  projectLimitsUsd: { "AI Tutor": 1_400n, "Support Copilot": 320n, "Research Agent": 360n, "Doc Search": 40n },
  strictProjects: ["Research Agent"],
  spike: true,
  projects: [
    {
      name: "AI Tutor", base: 470, weekend: 0.9, growth: 0.0045,
      models: [["gpt-4.1-mini", 0.5], ["claude-sonnet-4.5", 0.4], ["gpt-4.1", 0.1]],
      customers: [["acme-edu", 0.42], ["lumen-schools", 0.33], ["brightpath", 0.25]],
      features: ["lesson-chat", "lesson-chat", "grading"], agent: "tutor-v2",
      context: [30_000, 110_000], output: [600, 2600],
    },
    {
      name: "Support Copilot", base: 300, weekend: 0.85, growth: 0.002,
      models: [["claude-haiku-4.5", 0.7], ["gpt-4.1", 0.3]],
      customers: [["orbit-retail", 0.55], ["kestrel-bank", 0.45]],
      features: ["ticket-reply", "summarize"], agent: "triage-bot",
      context: [12_000, 48_000], output: [300, 1400],
    },
    {
      name: "Research Agent", base: 46, weekend: 0.95, growth: 0.003,
      models: [["gpt-5", 0.55], ["gemini-2.5-pro", 0.45]],
      customers: [["internal", 1]],
      features: ["deep-research"], agent: "researcher",
      context: [120_000, 260_000], output: [2000, 7000],
    },
    {
      name: "Doc Search", base: 260, weekend: 0.88, growth: 0.001,
      models: [["text-embedding-3-small", 0.7], ["gemini-2.5-flash", 0.3]],
      customers: [["acme-edu", 0.3], ["orbit-retail", 0.4], ["kestrel-bank", 0.3]],
      features: ["search"], agent: null,
      context: [1_000, 20_000], output: [200, 800],
    },
  ],
};

export const HELIOS: OrgSpec = {
  id: "a3b9e4c2-1f6d-4e7a-8b20-c5d7f9e1a604",
  name: "Helios Health",
  seed: 11,
  scale: 0.35,
  rootLimitUsd: 900n,
  projectLimitsUsd: { "Clinical Notes": 520n, "Patient Chat": 160n },
  strictProjects: ["Clinical Notes"],
  spike: false,
  projects: [
    {
      name: "Clinical Notes", base: 260, weekend: 0.3, growth: 0.002,
      models: [["claude-sonnet-4.5", 0.6], ["gpt-4.1", 0.4]],
      customers: [["st-marys", 0.6], ["valley-clinic", 0.4]],
      features: ["summarize"], agent: "scribe",
      context: [20_000, 70_000], output: [800, 2400],
    },
    {
      name: "Patient Chat", base: 380, weekend: 0.8, growth: 0.003,
      models: [["gemini-2.5-flash", 0.7], ["claude-haiku-4.5", 0.3]],
      customers: [["st-marys", 0.5], ["valley-clinic", 0.5]],
      features: ["triage"], agent: null,
      context: [4_000, 18_000], output: [200, 900],
    },
  ],
};

export interface NodeDef {
  node_id: string;
  parent_id: string | null;
  name: string;
  selector: Record<string, string>;
  window_kind: "month" | "lifetime" | "day" | "week" | "fixed";
  limit_nano: bigint;
  strict: boolean;
  suspended: boolean;
  version: number;
  escrow: "on" | "off";
  valid_from: string;
  project: string | null;
  perCustomer: boolean;
}

/** Columnar request store. Index i is one reservation (logical request). */
export interface Columns {
  n: number;
  at: Float64Array;
  project: Uint8Array;
  customer: Uint8Array;
  feature: Uint8Array;
  model: Uint8Array;
  state: Uint8Array;
  attempts: Uint8Array;
  input: Uint32Array;
  cached: Uint32Array;
  output: Uint32Array;
  reasoning: Uint32Array;
  charged: BigInt64Array;
  retry: BigInt64Array;
  bound: BigInt64Array;
  uncertain: BigInt64Array;
  provisional: BigInt64Array;
  latency: Uint32Array;
}

export interface DemoKey {
  key_id: string;
  scopes: string[];
  created_at: string;
  expires_at: string | null;
  revoked_at: string | null;
  node_subtree: string | null;
  label: string;
}

export interface World {
  spec: OrgSpec;
  now: Date;
  monthStart: number;
  cols: Columns;
  customers: string[];
  features: string[];
  nodes: NodeDef[];
  keys: DemoKey[];
}

export function costOf(modelIndex: number, input: number, cached: number, output: number, reasoning: number, at: number, now: number): bigint {
  const m = MODELS[modelIndex]!;
  const r = m.rates;
  let inputRate = r["input.text"] ?? 0n;
  if (m.model === "gemini-2.5-flash" && at < now - PRICE_CHANGE_DAYS_AGO * DAY_MS) inputRate = FLASH_OLD_INPUT;
  const uncached = BigInt(input - cached);
  return (
    uncached * inputRate +
    BigInt(cached) * (r["input.cache_read.text"] ?? inputRate) +
    BigInt(output) * (r["output.text"] ?? 0n) +
    BigInt(reasoning) * (r["output.reasoning"] ?? 0n)
  );
}

const HOUR_WEIGHTS = [2, 1, 1, 1, 1, 2, 3, 5, 8, 10, 11, 11, 10, 11, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2];

export function buildWorld(spec: OrgSpec, nowInput = new Date()): World {
  const now = nowInput.getTime();
  const rand = mulberry32(spec.seed);
  const today = Math.floor(now / DAY_MS) * DAY_MS;
  const nowDate = new Date(now);
  const monthStart = Date.UTC(nowDate.getUTCFullYear(), nowDate.getUTCMonth(), 1);
  const customers = [...new Set(spec.projects.flatMap((p) => p.customers.map(([c]) => c)))];
  const features = [...new Set(spec.projects.flatMap((p) => p.features))];

  // Budget tree: organization root → project nodes (monthly) → per-customer scope under the first project.
  const nodes: NodeDef[] = [];
  const rootId = demoId(spec.seed * 31 + 1, 0);
  const created = new Date(today - 120 * DAY_MS).toISOString();
  nodes.push({
    node_id: rootId, parent_id: null, name: `${spec.name}`, selector: {}, window_kind: "month",
    limit_nano: spec.rootLimitUsd * 1_000_000_000n, strict: false, suspended: false, version: 3,
    escrow: "off", valid_from: created, project: null, perCustomer: false,
  });
  spec.projects.forEach((p, i) => {
    nodes.push({
      node_id: demoId(spec.seed * 31 + 2, i), parent_id: rootId, name: p.name, selector: { project: p.name },
      window_kind: "month", limit_nano: (spec.projectLimitsUsd[p.name] ?? 100n) * 1_000_000_000n,
      strict: spec.strictProjects.includes(p.name), suspended: false, version: 2,
      escrow: i === 0 ? "on" : "off", valid_from: created, project: p.name, perCustomer: false,
    });
  });
  const first = spec.projects[0]!;
  nodes.push({
    node_id: demoId(spec.seed * 31 + 3, 0), parent_id: nodes[1]!.node_id, name: `${first.name} · per customer`,
    selector: { project: first.name, customer: "*" }, window_kind: "month",
    limit_nano: ((spec.projectLimitsUsd[first.name] ?? 100n) * 1_000_000_000n * 45n) / 100n,
    strict: false, suspended: false, version: 1, escrow: "off", valid_from: created, project: first.name, perCustomer: true,
  });

  // Generate rows into growable arrays, then freeze into typed columns.
  const rows: {
    at: number; p: number; c: number; f: number; m: number; s: number; a: number;
    in: number; ca: number; out: number; re: number; ch: bigint; rt: bigint; b: bigint; u: bigint; pv: bigint; lat: number;
  }[] = [];
  const strictSpend = new Map<string, bigint>();

  const makeRow = (at: number, pi: number, forced?: { model?: string; customer?: string; feature?: string; retryP?: number; contextBoost?: number }) => {
    const p = spec.projects[pi]!;
    const modelName = forced?.model ?? pick(rand, p.models);
    const mi = MODEL_INDEX.get(modelName)!;
    const custName = forced?.customer ?? pick(rand, p.customers);
    const ci = customers.indexOf(custName);
    const fi = features.indexOf(forced?.feature ?? p.features[between(rand, 0, p.features.length)]!);
    const model = MODELS[mi]!;
    const embedding = model.api === "embeddings";
    const input = Math.floor(between(rand, p.context[0], p.context[1]) * (forced?.contextBoost ?? 1));
    const cacheable = "input.cache_read.text" in model.rates;
    const cached = cacheable ? Math.floor(input * (0.25 + rand() * 0.45)) : 0;
    const output = embedding ? 0 : between(rand, p.output[0], p.output[1]);
    const reasoning = "output.reasoning" in model.rates ? between(rand, output, output * 4) : 0;
    let charged = costOf(mi, input, cached, output, reasoning, at, now);
    const bound = ((charged * BigInt(between(rand, 180, 320))) / 100n / 10_000_000n + 1n) * 10_000_000n;
    let attempts = 1;
    let retry = 0n;
    if (rand() < (forced?.retryP ?? (embedding ? 0.004 : 0.03))) {
      attempts = 2;
      // The first attempt timed out after the provider reported partial billable usage.
      retry = costOf(mi, Math.floor(input * 0.9), cached, Math.floor(output * 0.35), Math.floor(reasoning * 0.5), at, now);
      charged += retry;
    }
    let state = S.SETTLED_EXACT;
    let uncertain = 0n;
    let provisional = 0n;
    const age = now - at;
    if (Object.keys(model.rates).length === 0) {
      state = S.PARTIAL;
      uncertain = bound;
      charged = 0n;
      retry = 0n;
    } else if (age < 3 * DAY_MS && rand() < 0.004) {
      state = S.UNCERTAIN;
      uncertain = bound;
      charged = 0n;
      retry = 0n;
    } else if (age >= 3 * DAY_MS && age < 12 * DAY_MS && rand() < 0.0018) {
      state = S.PROVISIONAL;
      provisional = bound;
      charged = 0n;
      retry = 0n;
    } else if (age >= 12 * DAY_MS && rand() < 0.0006) {
      state = S.SETTLED_RESOLVED;
    }
    // Strict budget: deny admission when the verified bound no longer fits the remaining window.
    if (at >= monthStart && spec.strictProjects.includes(p.name)) {
      const limit = (spec.projectLimitsUsd[p.name] ?? 0n) * 1_000_000_000n;
      const spent = strictSpend.get(p.name) ?? 0n;
      if (spent + bound > limit) {
        state = S.DENIED;
        charged = 0n;
        retry = 0n;
        uncertain = 0n;
        provisional = 0n;
        attempts = 0;
      } else {
        strictSpend.set(p.name, spent + charged + uncertain + provisional);
      }
    }
    const lat = embedding ? between(rand, 80, 400) : between(rand, 900, 4200) + output * 6 + (attempts > 1 ? 30_000 : 0);
    rows.push({ at, p: pi, c: ci, f: fi, m: mi, s: state, a: attempts, in: input, ca: cached, out: output, re: reasoning, ch: charged, rt: retry, b: bound, u: uncertain, pv: provisional, lat });
  };

  for (let d = 89; d >= 0; d--) {
    const dayStart = today - d * DAY_MS;
    const weekday = new Date(dayStart).getUTCDay();
    const weekend = weekday === 0 || weekday === 6;
    spec.projects.forEach((p, pi) => {
      const trend = 1 + p.growth * (89 - d);
      const wave = 1 + 0.08 * Math.sin((89 - d) / 5.3 + pi);
      const count = Math.round(p.base * spec.scale * trend * wave * (weekend ? p.weekend : 1));
      for (let k = 0; k < count; k++) {
        const hour = pick(rand, HOUR_WEIGHTS.map((w, h) => [h, w] as const));
        const at = dayStart + hour * 3_600_000 + Math.floor(rand() * 3_600_000);
        if (at > now - 60_000) continue;
        // gpt-4.1-nano rollout in Support Copilot during the last four days: unpriced usage.
        const forced = d < 4 && pi === 1 && spec === NORTHWIND && rand() < 0.03 ? { model: "gpt-4.1-nano" } : undefined;
        makeRow(at, pi, forced);
      }
    });
  }

  if (spec.spike) {
    // Yesterday: acme-edu launched AI grading on AI Tutor with Claude Sonnet and long contexts;
    // provider timeouts caused retries. Add rows until yesterday is exactly +47.0% over the day before.
    const y0 = today - DAY_MS;
    const total = (from: number) => rows.reduce((s, r) => (r.at >= from && r.at < from + DAY_MS ? s + r.ch : s), 0n);
    const before = total(y0 - DAY_MS);
    const target = (before * 1470n) / 1000n;
    let guard = 0;
    while (total(y0) < target && guard++ < 5000) {
      const hour = pick(rand, HOUR_WEIGHTS.slice(8, 20).map((w, h) => [h + 8, w] as const));
      makeRow(y0 + hour * 3_600_000 + Math.floor(rand() * 3_600_000), 0, {
        model: "claude-sonnet-4.5", customer: "acme-edu", feature: "grading", retryP: 0.31, contextBoost: 1.15,
      });
      const last = rows[rows.length - 1]!;
      if (last.s !== S.SETTLED_EXACT) { last.s = S.SETTLED_EXACT; last.ch = costOf(last.m, last.in, last.ca, last.out, last.re, last.at, now) + last.rt; last.u = 0n; last.pv = 0n; }
    }
    // Trim the overshoot on the final row so the change lands on +47.0% (to one decimal).
    const over = total(y0) - target;
    const last = rows[rows.length - 1]!;
    if (over > 0n && last.ch > over) {
      const rate = MODELS[last.m]!.rates["input.text"]!;
      const cut = Number(over / rate);
      last.in -= cut;
      last.ch = costOf(last.m, last.in, last.ca, last.out, last.re, last.at, now) + last.rt;
    }
  }

  // A few live holds: requests in flight right now.
  for (let k = 0; k < 4; k++) {
    makeRow(now - between(rand, 5_000, 50_000), k % 2);
    const r = rows[rows.length - 1]!;
    r.s = S.HELD; r.ch = 0n; r.rt = 0n; r.u = 0n; r.pv = 0n; r.a = 1;
  }

  rows.sort((a, b) => a.at - b.at);
  const n = rows.length;
  const cols: Columns = {
    n,
    at: new Float64Array(n), project: new Uint8Array(n), customer: new Uint8Array(n), feature: new Uint8Array(n),
    model: new Uint8Array(n), state: new Uint8Array(n), attempts: new Uint8Array(n), input: new Uint32Array(n),
    cached: new Uint32Array(n), output: new Uint32Array(n), reasoning: new Uint32Array(n), charged: new BigInt64Array(n),
    retry: new BigInt64Array(n), bound: new BigInt64Array(n), uncertain: new BigInt64Array(n), provisional: new BigInt64Array(n),
    latency: new Uint32Array(n),
  };
  rows.forEach((r, i) => {
    cols.at[i] = r.at; cols.project[i] = r.p; cols.customer[i] = r.c; cols.feature[i] = r.f; cols.model[i] = r.m;
    cols.state[i] = r.s; cols.attempts[i] = r.a; cols.input[i] = r.in; cols.cached[i] = r.ca; cols.output[i] = r.out;
    cols.reasoning[i] = r.re; cols.charged[i] = r.ch; cols.retry[i] = r.rt; cols.bound[i] = r.b; cols.uncertain[i] = r.u;
    cols.provisional[i] = r.pv; cols.latency[i] = r.lat;
  });

  const keys: DemoKey[] = spec.projects.map((p, i) => ({
    key_id: demoId(spec.seed * 31 + 9, i).replace(/-/g, "").slice(0, 16),
    scopes: ["admit", "ingest"],
    created_at: new Date(today - (100 - i * 7) * DAY_MS).toISOString(),
    expires_at: i === 1 ? new Date(today + 9 * DAY_MS).toISOString() : null,
    revoked_at: null,
    node_subtree: nodes[i + 1]!.node_id,
    label: p.name,
  }));
  keys.push({
    key_id: demoId(spec.seed * 31 + 9, 99).replace(/-/g, "").slice(0, 16), scopes: ["admin"],
    created_at: new Date(today - 120 * DAY_MS).toISOString(), expires_at: null, revoked_at: null, node_subtree: null, label: "Operations",
  });
  keys.push({
    key_id: demoId(spec.seed * 31 + 9, 98).replace(/-/g, "").slice(0, 16), scopes: ["admit", "ingest"],
    created_at: new Date(today - 80 * DAY_MS).toISOString(), expires_at: null,
    revoked_at: new Date(today - 20 * DAY_MS).toISOString(), node_subtree: nodes[1]!.node_id, label: "Rotated",
  });

  return { spec, now: nowInput, monthStart, cols, customers, features, nodes, keys };
}

export function stateName(i: number): DemoState {
  return STATES[i]!;
}

export function requestId(world: World, i: number): string {
  // Time-ordered (UUIDv7-like) prefix keeps IDs sortable, like the server's.
  const ms = Math.floor(world.cols.at[i]!);
  const hex = ms.toString(16).padStart(12, "0");
  const tail = demoId(world.spec.seed, i);
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-7${tail.slice(15, 18)}-8${tail.slice(20, 23)}-${tail.slice(24, 36)}`;
}

export function indexOfRequest(world: World, id: string): number {
  const ms = parseInt(id.slice(0, 8) + id.slice(9, 13), 16);
  const { at, n } = world.cols;
  let lo = 0;
  let hi = n - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (at[mid]! < ms) lo = mid + 1;
    else hi = mid;
  }
  for (let i = lo; i < n && Math.floor(at[i]!) === ms; i++) if (requestId(world, i) === id) return i;
  return -1;
}

export function chainFor(world: World, i: number): { node_id: string; scope_key: string; window_id: string }[] {
  const p = world.cols.project[i]!;
  const project = world.spec.projects[p]!.name;
  const window = new Date(world.monthStart).toISOString().slice(0, 7);
  const chain = [{ node_id: world.nodes[0]!.node_id, scope_key: "", window_id: window }];
  const node = world.nodes.find((x) => x.project === project && !x.perCustomer);
  if (node) chain.push({ node_id: node.node_id, scope_key: "", window_id: window });
  const per = world.nodes.find((x) => x.project === project && x.perCustomer);
  if (per) chain.push({ node_id: per.node_id, scope_key: JSON.stringify({ customer: world.customers[world.cols.customer[i]!] }), window_id: window });
  return chain;
}
