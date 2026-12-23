import { Bound, UsageGateClient, UsageRecord, formatUsd } from 'usagegate-sdk';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL ?? 'http://localhost:8000',
  apiKey: process.env.USAGEGATE_API_KEY ?? 'ugk_replace_me',
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/tmp/usagegate-example',
  tags: { service: 'basic-example' },
});

// Use quote() for models that the server has prices for, or Bound.manual() for an endpoint whose
// price you manage yourself. Manual bounds are provisional and never accepted by strict budgets.
const bound = Bound.manual({
  nano: 500_000n, // 500 micro-USD = $0.0005
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
});

const reservation = ug.reserve(bound, { customer: 'example-customer' });
try {
  await reservation.open();
  let response: { requestId: string; text: string } | undefined;
  response = await reservation.run(
    async (attempt) => {
      // Replace with your own provider call. attempt.retriesTaken is the UsageGate attempt
      // index; pass the provider request id/usage through to settle().
      return { requestId: `example-${attempt.number}`, text: 'hello' };
    },
    { maxRetries: 0 },
  );
  const usage = new UsageRecord({
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
    status: 'complete',
    confirmed: { 'input.text': 12, 'output.text': 8 },
    attributes: { service_tier: 'default' },
    source: 'response',
  });
  await reservation.settle(usage, { httpStatus: 200, providerRequestId: response.requestId });
  console.log('response:', response.text, 'hold:', formatUsd(bound.holdNano, 6));
} catch (error) {
  await reservation.close(); // abandon if nothing dispatched, or record the uncertain outcome
  throw error;
} finally {
  await ug.close();
}
