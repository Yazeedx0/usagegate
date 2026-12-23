import assert from 'node:assert/strict';
import fs from 'node:fs';
import { test } from 'node:test';
import { localNumbers, steadyNumbers } from '../src/scripts/numbers.ts';

const folder = new URL('../src/i18n/', import.meta.url);
const read = (file: string): Record<string, string> => JSON.parse(fs.readFileSync(new URL(file, folder), 'utf8'));
const en = read('en.json');
const all = (text: string, pattern: RegExp): string[] => (text.match(pattern) ?? []).sort();
const NUMBER = /\d+(?:[.,]\d+)*/g;

for (const file of fs.readdirSync(folder).filter((f) => f.endsWith('.json') && f !== 'en.json')) {
  test(`${file} says what en.json says`, () => {
    const words = read(file);
    assert.deepEqual(Object.keys(words), Object.keys(en));
    for (const [key, source] of Object.entries(en)) {
      const text = words[key]!;
      assert.ok(text, `${key} is empty`);
      assert.deepEqual(all(text, /\{\w+\}/g), all(source, /\{\w+\}/g), `${key}: placeholders`);
      assert.deepEqual(all(text, /<[^>]+>/g), all(source, /<[^>]+>/g), `${key}: tags`);
      assert.deepEqual(all(text, /<code>.*?<\/code>/g), all(source, /<code>.*?<\/code>/g), `${key}: code`);
      const [ours, theirs] = [all(text, NUMBER), all(source, NUMBER)];
      for (const n of theirs) assert.ok(ours.includes(n), `${key}: ${n} is missing`);
      // Small numbers may be digits where English uses a word ("ten dollars"). Results may not appear from nowhere.
      for (const n of ours) assert.ok(theirs.includes(n) || Number(n) <= 100, `${key}: ${n} is not in the English`);
    }
  });
}

test('amounts keep their order in Arabic', () => {
  assert.equal(steadyNumbers('بقي $9.', 'ar'), 'بقي \u2066$9\u2069.');
  assert.equal(steadyNumbers('أضاف 36.7 ms', 'ar'), 'أضاف \u206636.7 ms\u2069');
  assert.equal(steadyNumbers('$9 left', 'en'), '$9 left');
});

test('numbers follow the reader, versions do not', () => {
  assert.equal(localNumbers('$1,000 in 36.7 ms', 'de'), '$1.000 in 36,7 ms');
  assert.equal(localNumbers('63,172', 'fr'), '63\u00a0172');
  assert.equal(localNumbers('$0.000070250', 'ru'), '$0,000070250');
  const names = 'v1.0, Python 3.11+, Apache-2.0, claude-sonnet-4.5';
  assert.equal(localNumbers(names, 'de'), names);
});
