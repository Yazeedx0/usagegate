// Deterministic PRNG so the demo scenario is identical on every load and in tests.
export function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function pick<T>(rand: () => number, weighted: readonly (readonly [T, number])[]): T {
  const total = weighted.reduce((s, [, w]) => s + w, 0);
  let r = rand() * total;
  for (const [value, w] of weighted) {
    r -= w;
    if (r <= 0) return value;
  }
  return weighted[weighted.length - 1]![0];
}

export function between(rand: () => number, lo: number, hi: number): number {
  return Math.floor(lo + rand() * (hi - lo));
}

/** Stable UUID-shaped identifier from a namespace and integer. Not random, not secret. */
export function demoId(namespace: number, n: number): string {
  const h = (x: number) => (x >>> 0).toString(16).padStart(8, "0");
  const a = Math.imul(n ^ 0x9e3779b9, 0x85ebca6b) ^ namespace;
  const b = Math.imul(n + namespace, 0xc2b2ae35);
  const c = Math.imul(a ^ (b >>> 13), 0x27d4eb2f);
  return `${h(namespace * 0x1000193 + n)}-${h(a).slice(0, 4)}-7${h(b).slice(1, 4)}-8${h(c).slice(1, 4)}-${h(c ^ a)}${h(b ^ n).slice(0, 4)}`;
}
