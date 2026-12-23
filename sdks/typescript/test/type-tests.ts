import type { LanguageModelMiddleware } from 'ai';
import OpenAIForBatches from 'openai';

import {
  AdmissionRejected,
  Bound,
  BudgetExceeded,
  Fact,
  UsageGateClient,
  Reservation,
  UnboundedRequest,
  UsageRecord,
  nanoFromUsd,
  withCustomer,
  type Batch,
  type EnforcementStatus,
  type GuardedStream,
  type UsageReport,
} from '../src/index.js';
import { openai } from '../src/openai.js';
import { usagegateMiddleware } from '../src/vercel.js';
import { ManagementClient } from '../src/management.js';

type Equal<A, B> = (<T>() => T extends A ? 1 : 2) extends <T>() => T extends B ? 1 : 2
  ? true
  : false;
type Expect<T extends true> = T;

const client = new UsageGateClient({
  serverUrl: 'http://localhost',
  apiKey: 'key',
  spoolDir: '/tmp/spool',
});
const bound = Bound.manual({
  nano: 1000n,
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
});
type HoldIsBigint = Expect<Equal<typeof bound.holdNano, bigint>>;
const reservation: Reservation = client.reserve(bound, { tags: { team: 'x' } });
const idType: string = reservation.reservationId;

const rounded: bigint = nanoFromUsd('0.05').rounded;

const usage = new UsageRecord({
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
  status: 'complete',
  confirmed: { 'input.text': 1 },
  source: 'response',
});
const status: 'complete' | 'partial' | 'missing' = usage.status;
// @ts-expect-error invalid usage status is rejected
new UsageRecord({ provider: 'openai', api: 'x', model: null, status: 'exact', source: 's' });

const budgetError = new BudgetExceeded({
  reservationId: 'id',
  node: null,
  reason: null,
  requestedNano: 1n,
});
const requested: bigint = budgetError.requestedNano;
const rejected = new AdmissionRejected(401, 'unauthenticated', 'bad key');
const code: string = rejected.errorCode;
const unbounded = new UnboundedRequest(['no profile']);
const reasons: readonly string[] = unbounded.reasons;

const scopedResult: number = withCustomer('cust-A', () => 42);

interface Completion {
  readonly id: string;
  readonly choices: ReadonlyArray<{ readonly message: { readonly content: string } }>;
}
interface Chunk {
  readonly id: string;
  readonly choices: ReadonlyArray<{ readonly delta: { readonly content?: string } }>;
}
interface StreamLike<T> extends AsyncIterable<T> {
  close(): void;
}
interface FakeOpenAI {
  readonly chat: {
    readonly completions: {
      create(params: Record<string, unknown>): Promise<Completion> | StreamLike<Chunk>;
    };
  };
  readonly responses: {
    create(params: Record<string, unknown>): Promise<{ readonly id: string }>;
  };
  readonly embeddings: {
    create(params: Record<string, unknown>): Promise<{ readonly object: 'list' }>;
  };
}
declare const fakeOpenAIClient: FakeOpenAI;
const calls = openai(client);
const chatPromise = calls.chat(fakeOpenAIClient, { model: 'gpt-4o-mini' });
type ChatResult = Expect<Equal<Awaited<typeof chatPromise>, Completion>>;
const streamPromise = calls.chatStream(fakeOpenAIClient, { model: 'gpt-4o-mini' });
type StreamResult = Expect<Equal<Awaited<typeof streamPromise>, GuardedStream<Chunk>>>;
type StreamUsage = Expect<Equal<GuardedStream<Chunk>['usage'], UsageReport | null>>;
const fetched: Promise<Bound> = client.fetchQuote('openai', 'chat.completions', { model: 'x' });

// @ts-expect-error invalid bound option type is rejected
void calls.chat(fakeOpenAIClient, { model: 'x' }, { bound: 'not-a-bound' });
// @ts-expect-error spoolDir is required
new UsageGateClient({ serverUrl: 'http://localhost', apiKey: 'key' });

const middleware: LanguageModelMiddleware = usagegateMiddleware(client);
const management = new ManagementClient({ serverUrl: 'http://localhost', apiKey: 'key' });
const versionPromise: Promise<number> = management.putCustomer('cust-A', {
  version: 0,
  plan: 'plan',
  reason: 'create',
});
const leased = new UsageGateClient({
  serverUrl: 'http://localhost',
  apiKey: 'key',
  spoolDir: '/tmp/spool',
  clientLeases: true,
  failOpen: true,
});
const enforcement: EnforcementStatus = leased.enforcementStatus();
type RemainingIsBigint = Expect<Equal<typeof enforcement.leaseRemainingNano, bigint>>;
const admittedBy: 'admission' | 'client_lease' | 'unenforced' = reservation.enforcement;
const fact = new Fact({
  instanceId: 'i'.repeat(10),
  localSeq: 1,
  sequence: 1,
  reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b',
  occurredAt: new Date(),
  kind: 'reservation_abandoned',
});

void [
  bound,
  reservation,
  idType,
  rounded,
  status,
  requested,
  code,
  reasons,
  scopedResult,
  chatPromise,
  streamPromise,
  fetched,
  middleware,
  versionPromise,
  admittedBy,
  fact,
];
void (null as unknown as HoldIsBigint);
void (null as unknown as ChatResult);
void (null as unknown as StreamResult);
void (null as unknown as StreamUsage);
void (null as unknown as RemainingIsBigint);

declare const ugForBatches: UsageGateClient;
const batchPromise: Promise<Batch> = openai(ugForBatches).submitBatch(
  new OpenAIForBatches({ apiKey: 'k' }),
  [['a', { model: 'gpt-4o-mini', messages: [], max_tokens: 1 }]],
  { tags: { team: 'x' }, createOptions: { metadata: { a: 'b' } } },
);
type BatchStatusValue = Awaited<ReturnType<Batch['wait']>>;
const waited: BatchStatusValue = 'ended';
void [batchPromise, waited];
