import type { APIRoute } from 'astro';
import fs from 'node:fs';
import path from 'node:path';
import { NAV } from '../../docs/nav';
import type { Entry } from '../../scripts/search';
import { anchor, operations, schemaAnchor, schemas } from '../../scripts/openapi';

const strip = (md: string): string => md
  .replace(/```[\s\S]*?```/g, (block) => block.replace(/```\w*/g, ' '))
  .replace(/<[^>]+>/g, ' ')
  .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
  .replace(/[`*_>#|]/g, ' ')
  .replace(/\s+/g, ' ')
  .trim();
const slugify = (text: string): string => text.toLowerCase().replace(/[^\p{L}\p{N}\s-]/gu, '').trim().replace(/\s+/g, '-');

/** One entry per section of every page, so a hit lands on the right heading. */
export const GET: APIRoute = () => {
  const root = path.resolve(import.meta.dirname, '../../docs');
  const entries: Entry[] = [];
  for (const file of fs.readdirSync(root).filter((f) => f.endsWith('.md'))) {
    const slug = file.replace(/\.md$/, '');
    const nav = NAV.find((n) => n.href === `/docs/${slug}`)!;
    const body = fs.readFileSync(path.join(root, file), 'utf8').replace(/^---[\s\S]*?---\n/, '');
    const parts = body.split(/^## /m);
    entries.push({ page: nav.title, title: nav.title, url: nav.href, text: `${nav.summary} ${strip(parts[0]!)}` });
    for (const part of parts.slice(1)) {
      const [heading, ...rest] = part.split('\n');
      entries.push({ page: nav.title, title: heading!.trim(), url: `${nav.href}#${slugify(heading!.trim())}`, text: strip(rest.join('\n')) });
    }
  }
  // Pages written as Astro files: a short description of each, since their text is not Markdown.
  const hand: [string, string, string][] = [
    ['/docs', 'Start here', 'UsageGate reserves the money before an AI call leaves your app. First guarded call, API key, demo server, install an SDK, wrap the call.'],
    ['/docs/examples', 'Examples', 'Guarded calls for OpenAI, Anthropic and Gemini in Python, TypeScript and Go. mypy strict, tsc, go vet. How the examples were checked.'],
    ['/docs/api', 'API reference', 'Every HTTP operation of the admission, management and console API, generated from the OpenAPI document.'],
  ];
  for (const [url, title, text] of hand) entries.push({ page: title, title, url, text });
  for (const [anchorId, title] of [['openai', 'OpenAI chat completion'], ['anthropic', 'Anthropic message'], ['gemini', 'Google Gemini']] as const) {
    entries.push({ page: 'Examples', title, url: `/docs/examples#${anchorId}`, text: `${title} example python typescript go tags budget` });
  }

  const doc = JSON.parse(fs.readFileSync(path.resolve(import.meta.dirname, '../../../../docs/frontend/openapi.json'), 'utf8'));
  for (const op of operations(doc)) {
    entries.push({ page: 'API reference', title: `${op.method} ${op.path}`, url: `/docs/api#${anchor(op)}`, text: `${op.summary} ${op.group} ${op.parameters.map((p) => p.name).join(' ')}` });
  }
  for (const s of schemas(doc)) {
    entries.push({ page: 'API reference · schemas', title: s.name, url: `/docs/api#${schemaAnchor(s.name)}`, text: `${s.description} ${s.fields.map((f) => f.name).join(' ')}` });
  }
  return new Response(JSON.stringify(entries), { headers: { 'content-type': 'application/json' } });
};
