/** Turns the console's OpenAPI document into the plain structures the API reference page prints. */

type Json = Record<string, unknown>;

export interface Field {
  name: string;
  type: string;
  required: boolean;
  description: string;
  /** Name of a schema in the document, when the field's type is one. */
  ref?: string;
}

export interface Parameter extends Field {
  in: string;
}

export interface Operation {
  id: string;
  method: string;
  path: string;
  summary: string;
  description: string;
  group: string;
  parameters: Parameter[];
  body: { type: string; ref?: string; required: boolean } | null;
  responses: { status: string; description: string; type: string; ref?: string }[];
}

export interface SchemaDoc {
  name: string;
  description: string;
  fields: Field[];
}

const METHODS = ['get', 'post', 'put', 'patch', 'delete'];

/** Groups, in reading order. The first matching prefix wins. */
const GROUPS: [string, string[]][] = [
  ['Admission and settlement', ['/v1/admissions', '/v1/quotes', '/v1/ingest', '/v1/client-leases', '/v1/failure-policy', '/v1/durability', '/v1/budgets']],
  ['Management', ['/v1/manage']],
  ['Records and analytics', ['/v1/records', '/v1/analytics', '/v1/requests', '/v1/views', '/v1/search', '/v1/events', '/v1/alerts', '/v1/notifications', '/v1/jobs', '/v1/billing', '/v1/pricing', '/v1/capabilities']],
  ['Sessions and console', ['/v1/auth', '/v1/setup', '/v1/agent', '/dashboard']],
  ['Health', ['/healthz', '/readyz']],
];

export const groupOf = (path: string): string => GROUPS.find(([, prefixes]) => prefixes.some((p) => path === p || path.startsWith(`${p}/`)))?.[0] ?? 'Other';
export const groupOrder = (): string[] => [...GROUPS.map(([name]) => name), 'Other'];

const refName = (ref: string): string => ref.split('/').pop() ?? ref;

/** A short type label such as `string (uuid)`, `array of Attempt` or `integer | null`. */
export function typeOf(schema: Json | undefined): { label: string; ref?: string } {
  if (!schema || Object.keys(schema).length === 0) return { label: 'any' };
  if (typeof schema.$ref === 'string') return { label: refName(schema.$ref), ref: refName(schema.$ref) };
  const options = (schema.anyOf ?? schema.oneOf) as Json[] | undefined;
  if (options) {
    const parts = options.map((o) => typeOf(o));
    const ref = parts.find((p) => p.ref)?.ref;
    return { label: [...new Set(parts.map((p) => p.label))].join(' | '), ref };
  }
  if (schema.type === 'array') {
    const item = typeOf(schema.items as Json | undefined);
    return { label: `array of ${item.label}`, ref: item.ref };
  }
  if (Array.isArray(schema.enum)) return { label: (schema.enum as unknown[]).map((v) => JSON.stringify(v)).join(' | ') };
  if (schema.const !== undefined) return { label: JSON.stringify(schema.const) };
  const type = Array.isArray(schema.type) ? (schema.type as string[]).join(' | ') : String(schema.type ?? 'any');
  return { label: typeof schema.format === 'string' ? `${type} (${schema.format})` : type };
}

/** The schemas a response may have. A choice between named schemas is listed one by one, so that each gets its link. */
function alternatives(schema: Json | undefined): (Json | undefined)[] {
  const options = (schema?.anyOf ?? schema?.oneOf) as Json[] | undefined;
  return options?.every((o) => typeof o.$ref === 'string') ? options : [schema];
}

function fieldsOf(schema: Json | undefined): Field[] {
  const properties = (schema?.properties ?? {}) as Record<string, Json>;
  const required = new Set((schema?.required ?? []) as string[]);
  return Object.entries(properties).map(([name, property]) => {
    const { label, ref } = typeOf(property);
    return { name, type: label, ref, required: required.has(name), description: String(property.description ?? '') };
  });
}

export function operations(doc: Json): Operation[] {
  const paths = (doc.paths ?? {}) as Record<string, Record<string, Json>>;
  const out: Operation[] = [];
  for (const [path, item] of Object.entries(paths)) {
    for (const method of METHODS) {
      const op = item[method];
      if (!op) continue;
      const parameters = ((op.parameters ?? []) as Json[]).map((p): Parameter => {
        const { label, ref } = typeOf(p.schema as Json | undefined);
        return { name: String(p.name), in: String(p.in), type: label, ref, required: p.required === true, description: String(p.description ?? '') };
      });
      const content = ((op.requestBody as Json | undefined)?.content ?? {}) as Record<string, { schema?: Json }>;
      const media = Object.keys(content)[0];
      const bodyType = media ? typeOf(content[media]?.schema) : null;
      const responses = Object.entries((op.responses ?? {}) as Record<string, Json>).flatMap(([status, r]) => {
        const rc = (r.content ?? {}) as Record<string, { schema?: Json }>;
        const first = Object.keys(rc)[0];
        const types = first ? alternatives(rc[first]?.schema).map(typeOf) : [{ label: 'no body', ref: undefined }];
        return types.map((t) => ({ status, description: String(r.description ?? ''), type: t.label, ref: t.ref }));
      });
      out.push({
        id: String(op.operationId ?? `${method}_${path}`),
        method: method.toUpperCase(),
        path,
        summary: String(op.summary ?? ''),
        description: String(op.description ?? ''),
        group: groupOf(path),
        parameters,
        body: bodyType ? { type: bodyType.label, ref: bodyType.ref, required: (op.requestBody as Json).required === true } : null,
        responses,
      });
    }
  }
  const order = groupOrder();
  return out.sort((a, b) => order.indexOf(a.group) - order.indexOf(b.group) || a.path.localeCompare(b.path) || METHODS.indexOf(a.method.toLowerCase()) - METHODS.indexOf(b.method.toLowerCase()));
}

export function schemas(doc: Json): SchemaDoc[] {
  const all = ((doc.components as Json | undefined)?.schemas ?? {}) as Record<string, Json>;
  return Object.entries(all)
    .map(([name, schema]) => ({ name, description: String(schema.description ?? ''), fields: fieldsOf(schema) }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export const anchor = (op: Pick<Operation, 'method' | 'path'>): string => `${op.method.toLowerCase()}-${op.path.replace(/[^a-zA-Z0-9]+/g, '-').replace(/^-|-$/g, '').toLowerCase()}`;
export const schemaAnchor = (name: string): string => `schema-${name.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`;
