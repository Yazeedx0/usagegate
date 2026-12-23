import { steadyNumbers } from './numbers';

/** The translated strings a component hands to its script in data-t. */
export const strings = (root: HTMLElement): Record<string, string> => JSON.parse(root.dataset.t ?? '{}') as Record<string, string>;

/** Fills {placeholders} in one of them. */
export const put = (text = '', vars: Record<string, string | number> = {}): string =>
  text.replace(/\{(\w+)\}/g, (whole, name: string) => String(vars[name] ?? whole));

export const language = (): string => document.documentElement.lang;

/** put(), for text a script writes into the page. */
export const say = (text = '', vars: Record<string, string | number> = {}): string => steadyNumbers(put(text, vars), language());
