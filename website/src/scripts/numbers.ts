/** Numbers are written the English way in every translation file, then shown the way the reader writes them. */
const locale = (tag: string): string => (tag === 'ar' ? 'ar-u-nu-latn' : tag);

export function number(value: number, tag = 'en', digits = 0): string {
  return value
    .toLocaleString(locale(tag), { minimumFractionDigits: digits, maximumFractionDigits: digits })
    // The site's fonts have no narrow no-break space, which French uses between thousands.
    .replaceAll('\u202f', '\u00a0');
}

/** Leaves versions and names alone: v1.0, 3.11+, Apache-2.0, claude-sonnet-4.5. */
export const localNumbers = (text: string, tag: string): string =>
  text.replace(/(?<![\w.,-])(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+)(?![\w+]|[.,]\d)/g, (written) => {
    const digits = written.split('.')[1]?.length ?? 0;
    return number(Number(written.replaceAll(',', '')), tag, digits);
  });

/**
 * After an Arabic letter, "$9" is drawn as "9$" and "36.7 ms" as "ms 36.7". Marking each amount as a
 * left-to-right island keeps it the way it was written.
 */
export const steadyNumbers = (text: string, tag: string): string =>
  tag === 'ar' ? text.replace(/(?<![\w.,/="-])(?:(?:Python|Node) )?\$?\d[\d.,]*\d*(?: (?:ms|nano)\b|\+|%)?/g, (amount) => {
    const end = /[.,]$/.exec(amount)?.[0] ?? '';
    return `\u2066${end ? amount.slice(0, -1) : amount}\u2069${end}`;
  }) : text;
