import OpenAI from 'openai';
import { UsageGateClient, withCustomer } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
  tags: { service: 'per-customer' },
});
const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);

async function handleRequest(customerId: string, prompt: string) {
  // Scope the trusted customer identity to this request's async context.
  return withCustomer(customerId, () =>
    calls.chat(
      provider,
      { model: 'gpt-4o-mini', messages: [{ role: 'user', content: prompt }], max_tokens: 128 },
      { tags: { feature: 'assistant' } },
    ),
  );
}

// Concurrent requests keep independent customer identities; no leakage across awaits.
const responses = await Promise.all([
  handleRequest('customer-a', 'hello'),
  handleRequest('customer-b', 'hello'),
  handleRequest('customer-c', 'hello'),
]);
console.log(responses.map((response) => response.choices[0]?.message.content));

// A pre-scoped client is also available when a request is permanently bound to one customer.
const customerA = ug.forCustomer('customer-a', { feature: 'assistant' });
const reservation = customerA.reserve(
  ug.quote('openai', 'chat.completions', {
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content: 'hello' }],
    max_tokens: 128,
  }),
);
await reservation.open();
await reservation.release(); // release when no attempt was dispatched
await ug.close();
