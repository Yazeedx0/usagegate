import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import { boundWith, covers, parseEnvelope } from '../src/envelope.js';
import {
  AdmissionClient,
  AdmissionRejected,
  AdmissionRequest,
  ANTHROPIC_RETRY,
  AnthropicProfile,
  Bound,
  BudgetExceeded,
  Fact,
  IncompatibleServer,
  UsageGateClient,
  NO_RETRY,
  NonBillableRegistry,
  OPENAI_RETRY,
  OpenAIProfile,
  RequestShapeError,
  UnboundedRequest,
  UsageFact,
  canonicalJson,
  classify,
  formatUsd,
  inspectException,
  measureRequest,
  nanoFromUsd,
  parseJsonLossless,
  stringifyJsonLossless,
  sumNano,
  toBigIntLossless,
  usageReporter,
  type Conditions,
  type RequestMeasurement,
  type UsageReport,
} from '../src/index.js';
import { measurementToJson } from '../src/measurement.js';
import { AiSdkReporter, reportToJson } from '../src/report.js';

const CONFORMANCE = fileURLToPath(new URL('../../../contracts/conformance/', import.meta.url));

type Json = Record<string, any>;

/** The fields of a report that the fixtures state. Counters may be numbers or decimal strings. */
function wire(report: UsageReport): Json {
  const context = { modelRequested: 'm', requested: {}, occurredAt: new Date(0) };
  const all = reportToJson(report, context) as Json;
  return Object.fromEntries(
    ['protocol', 'model', 'usage', 'service_tier', 'status', 'items', 'unreadable', 'stream'].map(
      (name) => [name, numbers(all[name])],
    ),
  );
}

function numbers(value: unknown): unknown {
  if (typeof value === 'string' && /^-?\d+(\.\d+)?$/.test(value)) return Number(value);
  if (Array.isArray(value)) return value.map(numbers);
  if (value === null || typeof value !== 'object') return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, numbers(item)]));
}

/** A measurement as a server reads it from the wire. */
function measurement(provider: string, api: string, model: string, data: Json): RequestMeasurement {
  return {
    provider,
    api,
    model,
    protocol: data['protocol'],
    textBytes: data['text_bytes'],
    messages: data['messages'],
    tools: data['tools'],
    tokenIds: data['token_ids'],
    outputCap: data['output_cap'],
    choices: data['choices'],
    reasoningDisabled: data['reasoning_disabled'],
    cacheWrites: data['cache_writes'],
    requested: data['requested'],
    unsupported: data['unsupported'],
  };
}

function fixture<T = Record<string, unknown>>(name: string): T {
  return JSON.parse(readFileSync(join(CONFORMANCE, name), 'utf8')) as T;
}

describe('language-neutral conformance fixtures', () => {
  it('asserts the manifest format', () => {
    const manifest = fixture<{ format: string; version: number; categories: string[] }>('manifest.json');
    expect(manifest.format).toBe('usagegate.conformance/1');
    expect(manifest.version).toBe(1);
    // Prices and bounds are computed by the server; this SDK has neither.
    const central = ['pricing', 'bounds'];
    expect(manifest.categories.filter((name) => !central.includes(name))).toEqual([
      'money',
      'measurements',
      'envelopes',
      'usage',
      'streaming',
      'ai_sdk',
      'facts',
      'retry',
      'errors',
      'lifecycle',
    ]);
  });

  it('money: conversion, presentation and lossless JSON', () => {
    const data = fixture<{
      nano_from_usd: Array<{ usd: string; rounded: string; residue: string }>;
      format_usd: Array<{ nanos: string; places: number; text: string }>;
      sum_nano: Array<{ values: string[]; total: string }>;
      lossless_json: Array<{ json: string; field: string; value: string }>;
      oversized_sum_error: { values: string[] };
    }>('money.json');
    for (const item of data.nano_from_usd) {
      const rounded = nanoFromUsd(item.usd);
      expect(rounded.rounded.toString()).toBe(item.rounded);
      expect(rounded.lossless).toBe(item.residue === '0/1');
    }
    for (const item of data.format_usd) {
      expect(formatUsd(BigInt(item.nanos), item.places)).toBe(item.text);
    }
    for (const item of data.sum_nano) {
      expect(sumNano(item.values.map((value) => BigInt(value))).toString()).toBe(item.total);
    }
    for (const item of data.lossless_json) {
      const parsed = parseJsonLossless(item.json) as Record<string, unknown>;
      expect(toBigIntLossless(parsed[item.field], item.field).toString()).toBe(item.value);
    }
    expect(() => sumNano(data.oversized_sum_error.values.map((value) => BigInt(value)))).toThrow();
  });

  it('measurements: sizes and price-relevant parameters of requests', () => {
    const data = fixture<{ cases: Json[]; errors: Json[] }>('measurements.json');
    for (const item of data.cases) {
      const measured = measureRequest(item['provider'], item['api'], item['request'], item['protocol']);
      expect(measurementToJson(measured), item['id']).toEqual(item['expected']);
      expect(measured.model, item['id']).toBe(item['request'].model);
    }
    for (const item of data.errors) {
      const { provider, api, request } = item;
      expect(() => measureRequest(provider, api, request), item['id']).toThrow(RequestShapeError);
    }
  });

  it('envelopes: the bound of a request from the rates of its class', () => {
    const data = fixture<{ envelope: Json; cases: Json[]; usable: Json[]; other_class: Json[] }>('envelopes.json');
    const { provider, api, model } = data.envelope as { provider: string; api: string; model: string };
    const envelope = parseEnvelope(data.envelope);
    expect(envelope.id).toBe(data.envelope['envelope_id']);
    for (const item of data.cases) {
      const bound = boundWith(envelope, measurement(provider, api, model, item['measurement']));
      expect(bound?.holdNano.toString(), item['id']).toBe(item['expected'].bound_nano);
      expect(bound?.quality, item['id']).toBe(item['expected'].quality);
    }
    const same = measurement(provider, api, model, data.cases[0]!['measurement']);
    for (const { at, expected } of data.usable) {
      expect(covers(envelope, same, Date.parse(at)), at).toBe(expected);
    }
    for (const other of data.other_class) {
      const measured = measurement(provider, api, model, other);
      expect(covers(envelope, measured, Date.parse('2026-06-01T00:00:00Z'))).toBe(false);
      expect(() => boundWith(envelope, measured)).toThrow(/another class/);
    }
    const changed = { ...data.envelope, scale: 40 };
    expect(() => parseEnvelope(changed)).toThrow(/does not match its id/);
  });

  it('usage: reports what the provider counted, without content', () => {
    const data = fixture<{ cases: Json[]; errors: Json[] }>('usage.json');
    // Contradictory counters are reported as they are: the server decides what they prove.
    for (const item of [...data.cases, ...data.errors]) {
      const options = { provider: item['provider'], ignored: item['ignored'] ?? [] };
      const report = usageReporter(item['report'].protocol, item['api'], options).respond(item['payload']);
      expect(wire(report), item['id']).toEqual(numbers(item['report']));
      expect(JSON.stringify(report)).not.toContain('PRIVATE');
    }
  });

  it('streaming: terminal, cumulative, duplicate and interrupted events', () => {
    for (const item of fixture<{ cases: Json[] }>('streaming.json').cases) {
      const options = { provider: item['provider'], ignored: item['ignored'] ?? [] };
      const reporter = usageReporter(item['report'].protocol, item['api'], options);
      for (const event of item['events']) reporter.feed(event);
      const report = reporter.report(item['interrupted']);
      expect(wire(report), item['id']).toEqual(numbers(item['report']));
      expect(JSON.stringify(report)).not.toContain('PRIVATE');
    }
  });

  it('ai_sdk: reports results and streams of the Vercel AI SDK', () => {
    for (const item of fixture<{ cases: Json[] }>('ai_sdk.json').cases) {
      const options = { provider: item['provider'], ignored: [] };
      const reporter = new AiSdkReporter(item['api'], options, item['tools']);
      let report: UsageReport;
      if (item['parts'] === undefined) {
        report = reporter.respond(item['result']);
      } else {
        for (const part of item['parts']) reporter.feed(part);
        report = reporter.report(item['interrupted']);
      }
      expect(wire(report), item['id']).toEqual(numbers(item['report']));
      expect(JSON.stringify(report)).not.toContain('PRIVATE');
    }
  });

  it('facts: canonical serialization, hashes and duplicate identity', () => {
    const data = fixture<{
      attempt_finished: Record<string, unknown>;
      expected_canonical_json: string;
      expected_payload_hash: string;
      duplicate_delivery: { event_id: string; second_delivery_payload_hash: string };
      attempt_reported: { fact: Json; expected_canonical_json: string; expected_payload_hash: string };
      reservation_settled: {
        fact: Record<string, unknown>;
        expected_canonical_json: string;
        expected_payload_hash: string;
      };
    }>('facts.json');
    const usageDoc = data.attempt_finished['usage'] as Record<string, unknown>;
    const usage = new UsageFact({
      provider: String(usageDoc['provider']),
      api: String(usageDoc['api']),
      modelRequested: String(usageDoc['model_requested']),
      model: usageDoc['model'] as string | null,
      status: usageDoc['status'] as 'complete',
      confirmed: usageDoc['confirmed'] as Record<string, number>,
      lowerBounds: usageDoc['lower_bounds'] as Record<string, number>,
      estimated: usageDoc['estimated'] as Record<string, number>,
      unknown: usageDoc['unknown'] as string[],
      attributes: usageDoc['attributes'] as Conditions,
      requested: usageDoc['requested'] as Conditions,
      occurredAt: new Date(String(usageDoc['occurred_at'])),
      source: String(usageDoc['source']),
    });
    const fact = new Fact({
      eventId: String(data.attempt_finished['event_id']),
      instanceId: String(data.attempt_finished['instance_id']),
      localSeq: Number(data.attempt_finished['local_seq']),
      sequence: Number(data.attempt_finished['sequence']),
      reservationId: String(data.attempt_finished['reservation_id']),
      occurredAt: new Date(String(data.attempt_finished['occurred_at'])),
      kind: 'attempt_finished',
      attemptNo: Number(data.attempt_finished['attempt_no']),
      intentId: String(data.attempt_finished['intent_id']),
      outcome: 'exact',
      httpStatus: Number(data.attempt_finished['http_status']),
      providerRequestId: String(data.attempt_finished['provider_request_id']),
      usage,
    });
    expect(fact.toJsonDict()).toEqual(data.attempt_finished);
    expect(fact.canonicalJson()).toBe(data.expected_canonical_json);
    expect(fact.payloadHash()).toBe(data.expected_payload_hash);
    expect(data.duplicate_delivery.event_id).toBe(fact.eventId);
    expect(data.duplicate_delivery.second_delivery_payload_hash).toBe(fact.payloadHash());

    const reported = data.attempt_reported.fact;
    const wanted = reported['report'] as Json;
    const second = new Fact({
      eventId: reported['event_id'],
      instanceId: reported['instance_id'],
      localSeq: reported['local_seq'],
      sequence: reported['sequence'],
      reservationId: reported['reservation_id'],
      occurredAt: new Date(reported['occurred_at']),
      kind: 'attempt_finished',
      attemptNo: reported['attempt_no'],
      intentId: reported['intent_id'],
      outcome: 'reported',
      httpStatus: reported['http_status'],
      providerRequestId: reported['provider_request_id'],
      report: {
        report: usageReporter('openai', 'chat.completions').respond({
          model: wanted['model'],
          service_tier: wanted['service_tier'],
          usage: wanted['usage'],
        }),
        modelRequested: wanted['model_requested'],
        requested: wanted['requested'],
        occurredAt: new Date(wanted['occurred_at']),
      },
    }).toJsonDict() as Json;
    // Only the name of the SDK differs from the fixture.
    const named = canonicalJson({ ...second, report: { ...second['report'], sdk: wanted['sdk'] } });
    expect(named).toBe(data.attempt_reported.expected_canonical_json);
    const digest = createHash('sha256').update(named).digest('hex');
    expect(digest).toBe(data.attempt_reported.expected_payload_hash);

    const rsDoc = data.reservation_settled.fact;
    const settled = new Fact({
      eventId: String(rsDoc['event_id']),
      instanceId: String(rsDoc['instance_id']),
      localSeq: Number(rsDoc['local_seq']),
      sequence: Number(rsDoc['sequence']),
      reservationId: String(rsDoc['reservation_id']),
      occurredAt: new Date(String(rsDoc['occurred_at'])),
      kind: 'reservation_settled',
      attempts: Number(rsDoc['attempts']),
      tags: rsDoc['tags'] as Conditions,
    });
    expect(settled.canonicalJson()).toBe(data.reservation_settled.expected_canonical_json);
    expect(settled.payloadHash()).toBe(data.reservation_settled.expected_payload_hash);
  });

  it('retry: profile decisions and deterministic delays', () => {
    const data = fixture<{
      should_retry: Array<{
        profile: string;
        status: number | null;
        headers: Record<string, string>;
        transport: boolean;
        expected: boolean;
      }>;
      delays: Array<{
        profile: string;
        retries_taken: number;
        headers: Record<string, string>;
        transport: boolean;
        status: number | null;
        sample: number;
        expected: number;
      }>;
    }>('retry.json');
    const profiles = {
      openai: new OpenAIProfile(() => Date.parse('2026-06-01T00:00:00Z')),
      anthropic: new AnthropicProfile(() => Date.parse('2026-06-01T00:00:00Z')),
      no_retry: NO_RETRY,
    } as const;
    for (const item of data.should_retry) {
      const profile = profiles[item.profile as keyof typeof profiles] ?? (item.profile === 'openai' ? OPENAI_RETRY : ANTHROPIC_RETRY);
      expect(
        profile.shouldRetry({
          status: item.status,
          headers: item.headers,
          transport: item.transport,
        }),
      ).toBe(item.expected);
    }
    for (const item of data.delays) {
      const profile = profiles[item.profile as keyof typeof profiles];
      const delay = profile.delay(
        item.retries_taken,
        { status: item.status, headers: item.headers, transport: item.transport },
        item.sample,
      );
      expect(delay).toBeCloseTo(item.expected, 9);
    }
  });

  it('errors: admission decoding, retry idempotency, denial, outcomes and registry', async () => {
    const data = fixture<{
      admission_http_errors: Array<{
        id: string;
        status: number;
        body: Record<string, unknown>;
        expected: { name: string; status: number; code: string; message: string };
      }>;
      admission_denied: {
        body: Record<string, unknown>;
        expected: { name: string; node: string; reason: string; requested_nano: string };
      };
      admission_retry_sequence: {
        first_status: number;
        first_headers: Record<string, string>;
        second_status: number;
        response: Record<string, unknown>;
        expected_request_count: number;
      };
      outcome_classification: Array<{
        id: string;
        error: { name: string; cause_code?: string; status?: number; error_type?: string };
        expected: string;
      }>;
      contracts: Json[];
      non_billable_registry: {
        entry: Record<string, unknown>;
        at_inside: string;
        at_expired: string;
        expected_inside: string;
        expected_expired: string;
      };
    }>('errors.json');

    const settings = {
      serverUrl: 'http://usagegate.invalid',
      apiKey: 'test-key',
      timeoutMs: 2000,
      requestTimeoutMs: 2000,
    };

    for (const item of data.admission_http_errors) {
      const transport: typeof fetch = async () =>
        new Response(JSON.stringify(item.body), {
          status: item.status,
          headers: { 'content-type': 'application/json' },
        });
      const client = new AdmissionClient({ ...settings, transport });
      const request = new AdmissionRequest({
        reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
        logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d',
        tags: { team: 'search' },
        boundNano: 1000000000n,
        boundQuality: 'provisional',
        provider: 'openai',
        api: 'chat.completions',
        model: 'gpt-4o-mini',
        leaseSeconds: 600,
      });
      try {
        await client.admit(request);
        throw new Error(`expected ${item.id} to fail`);
      } catch (error) {
        expect(error).toBeInstanceOf(AdmissionRejected);
        const rejected = error as AdmissionRejected;
        expect(rejected.name).toBe(item.expected.name);
        expect(rejected.status).toBe(item.expected.status);
        expect(rejected.errorCode).toBe(item.expected.code);
        expect(rejected.serverMessage).toBe(item.expected.message);
      }
    }

    {
      const bodies: string[] = [];
      let calls = 0;
      const seq = data.admission_retry_sequence;
      const transport: typeof fetch = async (_url, init) => {
        calls += 1;
        bodies.push(String(init?.body ?? ''));
        if (calls === 1) {
          return new Response(JSON.stringify({ error: { code: 'unavailable', message: 'retry' } }), {
            status: seq.first_status,
            headers: seq.first_headers,
          });
        }
        return new Response(JSON.stringify(seq.response), {
          status: seq.second_status,
          headers: { 'content-type': 'application/json' },
        });
      };
      const client = new AdmissionClient({ ...settings, transport });
      const request = new AdmissionRequest({
        reservationId: String(seq.response['reservation_id']),
        logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d',
        tags: {},
        boundNano: 1000000000n,
        boundQuality: 'provisional',
        provider: 'openai',
        api: 'chat.completions',
        model: 'gpt-4o-mini',
        leaseSeconds: 600,
      });
      const result = await client.admit(request);
      expect(calls).toBe(seq.expected_request_count);
      expect(bodies[0]).toBe(bodies[1]);
      expect(result.reservationId).toBe(String(seq.response['reservation_id']));
      expect(result.decision).toBe('admitted');
      expect(result.replay).toBe(true);
    }

    {
      const denied = data.admission_denied;
      let seen = 0;
      const transport: typeof fetch = async (_url, init) => {
        const body = parseJsonLossless(String(init?.body)) as Record<string, unknown>;
        seen += 1;
        const response = {
          ...denied.body,
          reservation_id: body['reservation_id'],
        };
        return new Response(JSON.stringify(response), {
          status: 200,
          headers: { 'UsageGate-Contracts': 'measurement=1, report=1' },
        });
      };
      const spool = mkdtempSync(join(tmpdir(), 'ug-conformance-'));
      try {
        const ug = new UsageGateClient({
          serverUrl: 'http://usagegate.invalid',
          apiKey: 'test-key',
          spoolDir: spool,
          ship: false,
          transport,
        });
        const bound = Bound.manual({
          nano: 1000000000n,
          provider: 'openai',
          api: 'chat.completions',
          model: 'gpt-4o-mini',
        });
        const reservation = ug.reserve(bound);
        try {
          await reservation.open();
          throw new Error('expected denied reservation to fail');
        } catch (error) {
          expect(error).toBeInstanceOf(BudgetExceeded);
          const deniedError = error as BudgetExceeded;
          expect(deniedError.name).toBe(denied.expected.name);
          expect(deniedError.node).toBe(denied.expected.node);
          expect(deniedError.reason).toBe(denied.expected.reason);
          expect(deniedError.requestedNano.toString()).toBe(denied.expected.requested_nano);
        }
        await ug.close(100);
        expect(seen).toBe(1);
      } finally {
        rmSync(spool, { recursive: true, force: true });
      }
    }

    for (const item of data.contracts) {
      const spool = mkdtempSync(join(tmpdir(), 'ug-contracts-'));
      const transport: typeof fetch = async (_url, init) => {
        const { reservation_id } = JSON.parse(String(init?.body)) as Json;
        const body = item['status'] === 200 ? { reservation_id, ...item['body'] } : item['body'];
        return new Response(JSON.stringify(body), { status: item['status'], headers: item['headers'] });
      };
      const { serverUrl, apiKey } = settings;
      const ug = new UsageGateClient({ serverUrl, apiKey, spoolDir: spool, ship: false, transport });
      try {
        const request = { model: 'm', max_tokens: 1, messages: [] };
        const opened = await ug.reserve(ug.quote('openai', 'chat.completions', request)).open().then(
          () => null,
          (error: unknown) => error,
        );
        const types: Record<string, unknown> = { AdmissionRejected, IncompatibleServer, UnboundedRequest };
        if (item['expected'] === null) expect(opened, item['id']).toBeNull();
        else expect(opened, item['id']).toBeInstanceOf(types[item['expected']]);
      } finally {
        await ug.close(100);
        rmSync(spool, { recursive: true, force: true });
      }
    }

    for (const item of data.outcome_classification) {
      const errorPayload: Record<string, unknown> = {};
      if (item.error.status !== undefined) errorPayload['status'] = item.error.status;
      if (item.error.error_type !== undefined) errorPayload['error'] = { type: item.error.error_type };
      const error = new Error(item.id) as Error & { status?: number; error?: unknown; cause?: unknown };
      Object.defineProperty(error, 'name', { value: item.error.name });
      Object.assign(error, errorPayload);
      if (item.error.cause_code !== undefined) error.cause = { code: item.error.cause_code };
      const failure = inspectException(error);
      const outcome = classify(failure, {
        provider: 'openai',
        api: 'chat.completions',
        registry: new NonBillableRegistry(),
        at: Date.parse('2026-06-01T00:00:00Z'),
      });
      expect(outcome, item.id).toBe(item.expected);
    }

    {
      const reg = data.non_billable_registry;
      const entry = reg.entry as {
        provider: string;
        api: string;
        http_status: number;
        error_type: string;
        experiment_ids: string[];
        verified_at: string;
        expires_at: string;
      };
      const registry = new NonBillableRegistry([
        {
          provider: entry.provider,
          api: entry.api,
          httpStatus: entry.http_status,
          errorType: entry.error_type,
          experimentIds: entry.experiment_ids,
          verifiedAt: Date.parse(entry.verified_at),
          expiresAt: Date.parse(entry.expires_at),
        },
      ]);
      const error = new Error('bad') as Error & { status?: number; error?: unknown };
      error.status = entry.http_status;
      error.error = { type: entry.error_type };
      const failure = inspectException(error);
      expect(
        classify(failure, {
          provider: entry.provider,
          api: entry.api,
          registry,
          at: Date.parse(reg.at_inside),
        }),
      ).toBe(reg.expected_inside);
      expect(
        classify(failure, {
          provider: entry.provider,
          api: entry.api,
          registry,
          at: Date.parse(reg.at_expired),
        }),
      ).toBe(reg.expected_expired);
    }
  });

  it('lifecycle: customer identity, request serialization and large integer encoding', () => {
    const data = fixture<{
      customer_identity: {
        valid: { customer: string; tags: Record<string, string>; expected_tags: Record<string, string> };
        conflicting: { customer: string; tags: Record<string, string> };
        invalid_customer: { customer: string };
        untouched_tags: { customer: null; tags: Record<string, string>; expected_tags: Record<string, string> };
      };
      admission_request: Record<string, unknown>;
      measured_admission_request: Json;
    }>('lifecycle.json');
    const identity = data.customer_identity;
    const valid = new AdmissionRequest({
      reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
      logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
      tags: identity.valid.tags,
      boundNano: 1000000000n,
      boundQuality: 'provisional',
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
      leaseSeconds: 600,
      customer: identity.valid.customer,
    });
    expect({ ...valid.tags }).toEqual(identity.valid.expected_tags);
    expect(() =>
      new AdmissionRequest({
        reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
        logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
        tags: identity.conflicting.tags,
        boundNano: 1000000000n,
        boundQuality: 'provisional',
        provider: 'openai',
        api: 'chat.completions',
        model: 'gpt-4o-mini',
        leaseSeconds: 600,
        customer: identity.conflicting.customer,
      }),
    ).toThrow();
    expect(() =>
      new AdmissionRequest({
        reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
        logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
        tags: {},
        boundNano: 1000000000n,
        boundQuality: 'provisional',
        provider: 'openai',
        api: 'chat.completions',
        model: 'gpt-4o-mini',
        leaseSeconds: 600,
        customer: identity.invalid_customer.customer,
      }),
    ).toThrow();
    const untouched = new AdmissionRequest({
      reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
      logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e',
      tags: identity.untouched_tags.tags,
      boundNano: 1000000000n,
      boundQuality: 'provisional',
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
      leaseSeconds: 600,
    });
    expect({ ...untouched.tags }).toEqual(identity.untouched_tags.expected_tags);

    const spec = data.admission_request;
    const request = new AdmissionRequest({
      reservationId: String(spec['reservation_id']),
      logicalCallId: String(spec['logical_call_id']),
      tags: spec['tags'] as Record<string, string>,
      boundNano: BigInt(String(spec['bound_nano'])),
      boundQuality: 'provisional',
      provider: String(spec['provider']),
      api: String(spec['api']),
      model: String(spec['model']),
      leaseSeconds: Number(spec['lease_seconds']),
      customer: String(spec['customer']),
    });
    const body = request.toBody();
    expect(Object.keys(body).sort()).toEqual([...(spec['expected_body_keys'] as string[])].sort());
    expect(body['tags']).toEqual(spec['expected_tags']);
    expect(body['bound_nano']).toBe(9007199254740993n);
    expect(stringifyJsonLossless(body)).toContain(String(spec['expected_json_contains']));

    const own = data.measured_admission_request;
    const { provider, api, model } = own as { provider: string; api: string; model: string };
    const measurements = (own['measurements'] as Json[]).map((one) => measurement(provider, api, model, one));
    const measuredBody = new AdmissionRequest({
      reservationId: own['reservation_id'],
      logicalCallId: own['logical_call_id'],
      tags: own['tags'],
      measured: { measurements, strict: false },
      provider,
      api,
      model,
      leaseSeconds: own['lease_seconds'],
      customer: own['customer'],
    }).toBody();
    expect(Object.keys(measuredBody).sort()).toEqual([...own['expected_body_keys']].sort());
    expect(measuredBody['tags']).toEqual(own['expected_tags']);
    expect(measuredBody['measurements']).toEqual(own['measurements']);
  });
});
