import { existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

/** Absolute path to one shipped data file (data/ sits at the package root). */
export function dataPath(...segments: string[]): string {
  const roots: string[] = [];
  if (typeof __dirname === 'string' && __dirname.length > 0) {
    roots.push(join(__dirname, '..', 'data'));
  }
  try {
    if (typeof import.meta !== 'undefined' && typeof import.meta.url === 'string') {
      roots.push(join(dirname(fileURLToPath(import.meta.url)), '..', 'data'));
    }
  } catch {
    // import.meta.url is unavailable in some eval contexts
  }
  roots.push(resolve(process.cwd(), 'data'));
  roots.push(resolve(process.cwd(), 'sdks', 'typescript', 'data'));
  for (const root of roots) {
    if (existsSync(join(root, 'provider_capabilities.json'))) {
      return join(root, ...segments);
    }
  }
  return join(roots[0] ?? resolve('data'), ...segments);
}
