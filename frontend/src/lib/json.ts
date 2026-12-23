// JSON with exact integers. JSON.parse silently rounds integers above 2^53; the server sends some
// nested amounts (e.g. reconciliation deltas) as raw numbers. `parseJson` re-quotes any integer
// literal that is not a safe integer so `nano()` can read it exactly. `stringifyJson` writes
// BigInt values as bare integer literals, which the API's Pydantic models expect.

export function parseJson<T = unknown>(text: string): T {
  return JSON.parse(quoteUnsafeIntegers(text)) as T;
}

export function quoteUnsafeIntegers(text: string): string {
  let out = "";
  let i = 0;
  const n = text.length;
  let last = 0;
  while (i < n) {
    const ch = text.charCodeAt(i);
    if (ch === 34 /* " */) {
      i++;
      while (i < n) {
        const c = text.charCodeAt(i);
        if (c === 92 /* \ */) i += 2;
        else if (c === 34) { i++; break; }
        else i++;
      }
      continue;
    }
    if (ch === 45 /* - */ || (ch >= 48 && ch <= 57)) {
      const start = i;
      i++;
      while (i < n) {
        const c = text.charCodeAt(i);
        if ((c >= 48 && c <= 57) || c === 46 || c === 101 || c === 69 || c === 43 || c === 45) i++;
        else break;
      }
      const literal = text.slice(start, i);
      if (/^-?\d{16,}$/.test(literal) && !Number.isSafeInteger(Number(literal))) {
        out += text.slice(last, start) + `"${literal}"`;
        last = i;
      }
      continue;
    }
    i++;
  }
  return last === 0 ? text : out + text.slice(last);
}

export function stringifyJson(value: unknown): string {
  const marker = `__ug_bigint_${Math.random().toString(36).slice(2)}__`;
  const json = JSON.stringify(value, (_key, v: unknown) =>
    typeof v === "bigint" ? `${marker}${v.toString()}` : v,
  );
  return json.replace(new RegExp(`"${marker}(-?\\d+)"`, "g"), "$1");
}
