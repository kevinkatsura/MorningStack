import { defineConfig } from 'astro/config';

const siteUrl = process.env.SITE_URL || 'https://example.github.io';
const siteBase = process.env.SITE_BASE || '/';

export default defineConfig({
  site: siteUrl,
  base: siteBase,
  output: 'static',
  trailingSlash: 'always',
});
