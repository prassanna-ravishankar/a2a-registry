import { fileURLToPath } from 'node:url';
const relative = path => fileURLToPath(new URL(path, import.meta.url));

export default {
  root: relative('./'),
  publicDir: false,
  envDir: false,
  resolve: { alias: { '@': relative('../src') } },
  css: { postcss: relative('../') },
  build: { outDir: relative('../../cloudflare/.wrangler/admin'), emptyOutDir: true },
};
