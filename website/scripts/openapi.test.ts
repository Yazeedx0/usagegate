import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { anchor, groupOf, operations, schemaAnchor, schemas, typeOf } from '../src/scripts/openapi.ts';

const doc = JSON.parse(fs.readFileSync(path.resolve(import.meta.dirname, '../../docs/frontend/openapi.json'), 'utf8'));

test('every operation in the document is listed once, with a unique anchor', () => {
  const expected = Object.values(doc.paths as Record<string, object>).reduce((n, item) => n + Object.keys(item).filter((m) => ['get', 'post', 'put', 'patch', 'delete'].includes(m)).length, 0);
  const ops = operations(doc);
  assert.equal(ops.length, expected);
  assert.equal(new Set(ops.map(anchor)).size, ops.length);
});

test('no operation falls into the catch-all group', () => {
  assert.deepEqual(operations(doc).filter((o) => o.group === 'Other').map((o) => `${o.method} ${o.path}`), []);
});

test('the admission operation exposes its body and a response schema', () => {
  const admit = operations(doc).find((o) => o.method === 'POST' && o.path === '/v1/admissions');
  assert.ok(admit);
  assert.equal(admit.body?.ref, 'AdmissionBody');
  assert.ok(admit.responses.some((r) => r.status === '200' && r.ref === 'DecisionOut'));
  assert.ok(schemas(doc).find((s) => s.name === 'AdmissionBody')!.fields.length > 0);
});

test('every schema a field or operation points to exists', () => {
  const names = new Set(schemas(doc).map((s) => s.name));
  for (const op of operations(doc)) {
    if (op.body?.ref) assert.ok(names.has(op.body.ref), `${op.path} body ${op.body.ref}`);
    for (const r of op.responses) if (r.ref) assert.ok(names.has(r.ref), `${op.path} response ${r.ref}`);
  }
  for (const s of schemas(doc)) for (const f of s.fields) if (f.ref) assert.ok(names.has(f.ref), `${s.name}.${f.name} -> ${f.ref}`);
});

test('type labels', () => {
  assert.equal(typeOf({ type: 'string', format: 'uuid' }).label, 'string (uuid)');
  assert.equal(typeOf({ anyOf: [{ type: 'integer' }, { type: 'null' }] }).label, 'integer | null');
  assert.deepEqual(typeOf({ type: 'array', items: { $ref: '#/components/schemas/Attempt' } }), { label: 'array of Attempt', ref: 'Attempt' });
  assert.equal(typeOf({}).label, 'any');
});

test('grouping and anchors', () => {
  assert.equal(groupOf('/v1/manage/budgets/{node}'), 'Management');
  assert.equal(groupOf('/dashboard/{org}/ask'), 'Sessions and console');
  assert.equal(anchor({ method: 'PUT', path: '/v1/manage/budgets/{node}/failure-policy' }), 'put-v1-manage-budgets-node-failure-policy');
  assert.equal(schemaAnchor('AdmissionBody'), 'schema-admissionbody');
});
