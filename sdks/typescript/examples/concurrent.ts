import OpenAI from 'openai';
import { UsageGateClient, withCustomer } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
  tags: { service: 'concurrent-example' },
});
const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);

const customers = Array.from({ length: 25 }, (_, index) => `customer-${index}`);
const outcomes = await Promise.allSettled(
  customers.flatMap((customer, index) =>
    Array.from({ length: 4 }, (_, call) =>
      withCustomer(customer, () =>
        calls.chat(
          provider,
          {
            model: 'gpt-4o-mini',
            messages: [{ role: 'user', content: `request ${call}` }],
            max_tokens: 128,
          },
          { tags: { batch: 'concurrent' } },
        ),
      ),
    ),
  ),
);
const admitted = outcomes.filter((outcome) => outcome.status === 'fulfilled').length;
const denied = outcomes.filter(
  (outcome) =>
    outcome.status === 'rejected' && outcome.reason instanceof Error && outcome.reason.name === 'BudgetExceeded',
).length;
console.log({ total: outcomes.length, admitted, denied });
await ug.flush();
await ug.close();
