import { defineConfig } from 'tsup';

export default defineConfig({
  entry: {
    index: 'src/index.ts',
    openai: 'src/openai.ts',
    anthropic: 'src/anthropic.ts',
    google: 'src/google.ts',
    compatible: 'src/compatible.ts',
    vercel: 'src/vercel.ts',
    management: 'src/management.ts',
    worker: 'src/spool/worker.ts',
  },
  format: ['esm', 'cjs'],
  dts: { entry: { index: 'src/index.ts', openai: 'src/openai.ts', anthropic: 'src/anthropic.ts', google: 'src/google.ts', compatible: 'src/compatible.ts', vercel: 'src/vercel.ts', management: 'src/management.ts' } },
  sourcemap: true,
  clean: true,
  splitting: false,
  treeshake: true,
  target: 'node22',
  external: ['node:sqlite'],
  outExtension({ format }) {
    return { js: format === 'cjs' ? '.cjs' : '.js' };
  },
});
