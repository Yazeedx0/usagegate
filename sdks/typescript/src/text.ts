/** Length in characters (code points), as the server counts it. `length` counts UTF-16 units. */
export function characters(text: string): number {
  return [...text].length;
}

export function clipCharacters(text: string, limit: number): string {
  return text.length <= limit ? text : [...text].slice(0, limit).join('');
}

/** Without what PostgreSQL text cannot hold: NUL, and halves of surrogate pairs. */
export function storable(text: string): string {
  return Buffer.from(text.replaceAll('\0', ''), 'utf8').toString('utf8');
}

/** Match Python datetime.isoformat() in UTC (used for canonical fact hashing). */
export function formatIsoTimestamp(date: Date): string {
  const iso = date.toISOString();
  const base = iso.slice(0, 19);
  const millis = iso.slice(20, 23);
  return millis === '000' ? `${base}+00:00` : `${base}.${millis}000+00:00`;
}
