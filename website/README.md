# UsageGate website

The public site for UsageGate: the landing page, the evidence page and the developer documentation under `/docs`. Static Astro, no UI framework, no backend, no tracking. It shares nothing with the console in `frontend/`.

## Run it

Node 22.18 or newer.

```sh
npm ci
npm run dev        # http://localhost:4321
```

## Build and check

```sh
npm run build            # type check, then dist/
npm run preview          # serve dist/ on http://localhost:4321
npm test                 # the race simulation and the API reference generator
npm run check:links      # internal links, anchors, and repository files on origin/development
npm run check:docs       # commands, routes, error names and paths named in /docs, against the repository
npm run check:snippets   # samples against the real SDKs (see below)
npx playwright install chromium   # once, for the commands below
npm run verify           # accessibility, keyboard, every interaction (needs preview running)
npm run verify:docs      # the same for /docs: search, language switch, API filter, phones (needs preview running)
npm run shots            # docs/screenshots at six sizes (needs preview running)
npm run assets           # regenerate icons, social card and the proposed mark
```

`check:snippets` needs the workspace environment (`uv sync` in the repository root), a built TypeScript SDK (`npm ci && npm run build` in `sdks/typescript`), and Docker for the Go samples. `npm run check:snippets -- --skip-go` runs without Docker and reports the Go samples as skipped.

Links to repository files are checked against `origin/development`. On a branch that adds files, set `LINKS_REF`, for example `LINKS_REF=origin/my-branch npm run check:links`.

`check:docs` needs `uv sync` too, because it asks the `usagegate` command for its flags.

If port 4321 is taken: `npm run preview -- --port 4330`, then `npm run verify -- http://localhost:4330`.

## Deploy

`dist/` is plain files, so any static host works. Set the public address at build time. Canonical links, the social card and the sitemap depend on it:

```sh
SITE_URL=https://your-domain.example npm run build
```

The site runs on Cloudflare Pages (`wrangler.jsonc`). To deploy it, from this folder:

```sh
SITE_URL=https://usagegate.pages.dev npm run build && npx wrangler pages deploy --branch main
```

On any other host, serve `404.html` for unknown paths with a 404 status. Files under `/_astro/` have hashed names and can be cached forever. Files in `/fonts/` don't, so give them a shorter lifetime.

Before the first deploy, make the GitHub repository public. Until then its links, and the `git clone` command on the page, fail for visitors.

## Where things are

- `src/components/`: one file per section, in page order in `src/pages/index.astro`
- `src/pages/evidence.astro`: every published number, its limits and its source
- `src/docs/`: the documentation pages in Markdown. `nav.ts` sets their order
- `src/pages/docs/`: the start, examples and API reference pages. The API reference is built from `docs/frontend/openapi.json`
- `src/layouts/Docs.astro`: the documentation frame with search and the language switch
- `src/snippets/`: code samples. A trailing `# +` or `// +` marks a line UsageGate adds
- `src/scripts/`: type fitting, springs, the race simulation
- `docs/DESIGN.md`: why it looks like this, what was measured, what is still open

Fonts are Anybody, Archivo and Martian Mono, all under the SIL Open Font License (texts in `public/fonts/`).

## Languages

The home page is built once per file in `src/i18n/`. `en.json` is the source; the evidence page, the 404 page
and the linked documentation are English only. The translations were written by AI and have not been reviewed
by native speakers, and each page says so.

- To fix a translation, edit `src/i18n/<code>.json`. Write numbers the English way (`1,000`, `36.7`); the build
  shows them in the reader's format.
- To add a language, add its file, then its name to `src/i18n/index.ts` and `scripts/readmes.mjs`.
- `npm test` checks that no translation lost a number, tag, placeholder or command.
- `node scripts/langs.mjs <outDir> <url>` opens every language at two sizes and reports text that is cut off.
- `node scripts/readmes.mjs` rewrites the short READMEs in `docs/i18n/`.
