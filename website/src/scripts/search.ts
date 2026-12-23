export interface Entry {
  /** Page name, shown under the result. */
  page: string;
  /** Section heading, or the operation for an API entry. */
  title: string;
  url: string;
  /** Plain text of the section, lower-cased words are matched against it. */
  text: string;
}

const words = (value: string): string[] => value.toLowerCase().split(/[^\p{L}\p{N}_/.-]+/u).filter((w) => w.length > 1);

/**
 * Scores entries for a query. Every query word must appear somewhere in the entry. A word in the title
 * counts most, a word in the page name next, and a word in the body least. Prefixes match, so typing
 * "settl" finds "settlement". Returns the best `limit` entries, best first.
 */
export function rank(entries: Entry[], query: string, limit = 8): Entry[] {
  const terms = words(query);
  if (terms.length === 0) return [];
  const scored: { entry: Entry; score: number }[] = [];
  for (const entry of entries) {
    const title = words(entry.title);
    const page = words(entry.page);
    const body = entry.text.toLowerCase();
    let score = 0;
    let all = true;
    for (const term of terms) {
      let best = 0;
      if (title.some((w) => w === term)) best = 12;
      else if (title.some((w) => w.startsWith(term))) best = 8;
      else if (entry.title.toLowerCase().includes(term)) best = 6; // part of a path, such as "failure-policy"
      else if (page.some((w) => w.startsWith(term))) best = 4;
      else if (body.includes(` ${term}`) || body.startsWith(term)) best = 2;
      else if (body.includes(term)) best = 1;
      if (best === 0) { all = false; break; }
      score += best;
    }
    if (all) scored.push({ entry, score });
  }
  return scored.sort((a, b) => b.score - a.score || a.entry.title.localeCompare(b.entry.title)).slice(0, limit).map((s) => s.entry);
}
