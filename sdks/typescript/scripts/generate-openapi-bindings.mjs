// Generates a public-surface operation map from the authoritative OpenAPI document.
// Generated API bindings stay separate from handwritten financial/lifecycle SDK code.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, '..', '..', '..');
const source = process.argv[2] ?? join(root, 'docs', 'frontend', 'openapi.json');
const target = join(here, '..', 'src', 'generated', 'public-operations.ts');
const document = JSON.parse(readFileSync(source, 'utf8'));
const prefixes = ['/v1/admissions', '/v1/quotes', '/v1/ingest', '/v1/durability', '/v1/manage'];
const operations = [];
for (const [path, methods] of Object.entries(document.paths ?? {})) {
  if (!prefixes.some((prefix) => path === prefix || path.startsWith(prefix + '/') || path.startsWith(prefix + '{'))) continue;
  for (const [method, operation] of Object.entries(methods)) {
    if (!operation || typeof operation !== 'object') continue;
    operations.push({
      operationId: operation.operationId ?? `${method}:${path}`,
      method: method.toUpperCase(),
      path,
      requestSchema: operation.requestBody?.content?.['application/json']?.schema?.$ref ?? null,
      responseSchemas: Object.fromEntries(
        Object.entries(operation.responses ?? {}).map(([status, response]) => [
          status,
          response?.content?.['application/json']?.schema?.$ref ?? null,
        ]),
      ),
    });
  }
}
operations.sort((a, b) => a.operationId.localeCompare(b.operationId));
const schemaNames = Object.keys(document.components?.schemas ?? {}).sort();
const content = `// GENERATED from docs/frontend/openapi.json by scripts/generate-openapi-bindings.mjs.
// Do not edit manually. These generated API bindings are intentionally isolated from the
// handwritten public SDK (financial semantics, lifecycle and provider integrations).
/* eslint-disable */
export const GENERATED_OPENAPI_CONTRACT_VERSION = ${JSON.stringify(document.info?.version ?? 'unknown')};
export const PUBLIC_API_OPERATIONS = ${JSON.stringify(operations, null, 2)} as const;
export const OPENAPI_SCHEMA_NAMES = ${JSON.stringify(schemaNames, null, 2)} as const;
export type PublicOperationId = (typeof PUBLIC_API_OPERATIONS)[number]['operationId'];
`;
mkdirSync(dirname(target), { recursive: true });
writeFileSync(target, content);
console.log(`generated ${operations.length} public API operations and ${schemaNames.length} schema names -> ${target}`);
