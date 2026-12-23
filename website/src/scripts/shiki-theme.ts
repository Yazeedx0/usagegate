/** Four tones on ink, shared with the landing page. The lines UsageGate adds are the only thing in colour. */
export const theme: any = {
  name: 'ug-ink', type: 'dark', fg: '#cddbc8', bg: '#0b1f1a',
  settings: [
    { settings: { foreground: '#cddbc8' } },
    { scope: ['string', 'constant.numeric', 'constant.language'], settings: { foreground: '#ffffff' } },
    { scope: ['keyword', 'storage', 'keyword.operator'], settings: { foreground: '#9db59a' } },
    { scope: ['comment'], settings: { foreground: '#8ba388' } },
  ],
};

export const MARK = /\s*(#|\/\/) \+$/;
export const clean = (source: string): string => source.trimEnd().split('\n').map((line) => line.replace(MARK, '')).join('\n');
export const added = (source: string): Set<number> => new Set(source.split('\n').flatMap((line, i) => (MARK.test(line) ? [i + 1] : [])));
export const mark = (lines: Set<number>) => ({
  line(node: any, line: number) { if (lines.has(line)) this.addClassToHast(node, 'new'); },
} as any);
