import sitemap from '@astrojs/sitemap';
import { defineConfig } from 'astro/config';
import { theme } from './src/scripts/shiki-theme.ts';

// Canonical URLs, the sitemap and the social card need the public origin. Set SITE_URL when building
// for deployment; nothing is assumed about the final domain.
const site = process.env.SITE_URL ?? 'http://localhost:4321';

export default defineConfig({
  site,
  output: 'static',
  trailingSlash: 'ignore',
  integrations: [sitemap()],
  devToolbar: { enabled: false },
  // Code blocks in the Markdown documentation use the same tones as the rest of the site.
  markdown: { shikiConfig: { theme } },
});
