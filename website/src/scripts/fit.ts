import glyphs from './glyphs.json' with { type: 'json' };

const NARROW = 50;
const WIDE = 150;
const table = glyphs as unknown as Record<string, [number, number]>;

export interface Fit {
  /** font-stretch per letter, in percent */
  widths: number[];
  /** extra space between letters, in em, once every letter is as wide as the font allows */
  tracking: number;
  /** below 1 when even the narrowest letters are wider than the space, and the whole line has to give */
  scale: number;
}

/** Accents do not change a capital's width, so É is measured as E. */
const plain = (char: string): string => char.normalize('NFD')[0]!;

/** False for scripts the display font does not have. Those lines are stretched whole instead. */
export const setsByLetter = (text: string): boolean => [...text].every((char) => plain(char) in table);

function advance(char: string, width: number): number {
  const [narrow, wide] = table[plain(char)] ?? table['O']!;
  return narrow + ((wide - narrow) * (width - NARROW)) / (WIDE - NARROW);
}

/**
 * Typesets one line so it ends exactly at the latch. Letters queue: the ones that arrived first
 * (closest to the bar) are squeezed hardest, by `ramp` width units across the line.
 */
export function fitLine(text: string, em: number, ramp = 85): Fit {
  const chars = [...text];
  const last = Math.max(1, chars.length - 1);
  const at = (level: number): number[] =>
    chars.map((_, i) => Math.min(WIDE, Math.max(NARROW, level - ramp * (i / last) ** 1.5)));
  const total = (widths: number[]): number => widths.reduce((sum, w, i) => sum + advance(chars[i]!, w), 0);

  let low = NARROW;
  let high = WIDE + ramp;
  if (total(at(low)) >= em) return { widths: at(low), tracking: 0, scale: em / total(at(low)) };
  if (total(at(high)) <= em) return { widths: at(high), tracking: (em - total(at(high))) / last, scale: 1 };
  for (let step = 0; step < 24; step += 1) {
    const middle = (low + high) / 2;
    if (total(at(middle)) > em) high = middle;
    else low = middle;
  }
  return { widths: at(low), tracking: 0, scale: 1 };
}

/** Horizontal scale that makes a line of any script fill `em`, guessed from typical widths until the browser measures it. */
export function stretchLine(text: string, em: number): number {
  const wide = (char: string): number => (/[\u3000-\u9fff\uac00-\ud7af]/.test(char) ? 1 : /[\u0600-\u06ff]/.test(char) ? 0.5 : /\p{M}/u.test(char) ? 0 : 0.72);
  return em / [...text].reduce((sum, char) => sum + wide(char), 0);
}
