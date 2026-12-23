import { localNumbers, steadyNumbers } from '../scripts/numbers';
import { put } from '../scripts/strings';
import en from './en.json';

export type Key = keyof typeof en;
type Words = Record<Key, string>;

/** URL segment → name shown in the menu, and the BCP 47 tag used for `lang` and number formats. */
export const LANGUAGES: Record<string, { name: string; tag: string }> = {
  en: { name: 'English', tag: 'en' },
  zh: { name: '简体中文', tag: 'zh-CN' },
  ja: { name: '日本語', tag: 'ja' },
  ko: { name: '한국어', tag: 'ko' },
  es: { name: 'Español', tag: 'es' },
  pt: { name: 'Português', tag: 'pt-BR' },
  fr: { name: 'Français', tag: 'fr' },
  de: { name: 'Deutsch', tag: 'de' },
  ru: { name: 'Русский', tag: 'ru' },
  tr: { name: 'Türkçe', tag: 'tr' },
  ar: { name: 'العربية', tag: 'ar' },
  hi: { name: 'हिन्दी', tag: 'hi' },
  id: { name: 'Indonesia', tag: 'id' },
};

// Strings may hold the inline tags their English source has; scripts/i18n.test.ts checks that.
const files = import.meta.glob<Words>('./*.json', { eager: true, import: 'default' });

/** The strings for the page at `url`. Anything that is not a language folder is English. */
export function speak(url: URL) {
  const segment = url.pathname.split('/')[1] ?? '';
  const code = segment in LANGUAGES ? segment : 'en';
  const { tag } = LANGUAGES[code]!;
  const words = files[`./${code}.json`]!;
  const t = (key: Key, vars?: Record<string, string | number>): string => steadyNumbers(put(localNumbers(words[key], tag), vars), tag);
  return {
    code,
    tag,
    t,
    home: code === 'en' ? '/' : `/${code}/`,
    /** A headline broken into lines. */
    lines: (key: Key): string[] => t(key).split('|'),
    /** Strings a page script needs, for a data attribute. */
    pack: (...keys: Key[]): string => JSON.stringify(Object.fromEntries(keys.map((key) => [key, localNumbers(words[key], tag)]))),
  };
}
