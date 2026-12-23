import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});
const client = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);

// Non-streaming chat completion
const reply = await calls.chat(
  client,
  {
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content: 'Say hello in five words.' }],
    max_tokens: 64,
  },
  { customer: 'acme-corporation', tags: { team: 'support' } },
);
console.log(reply.choices[0]?.message.content);

// Streaming chat completion (usage arrives in the final chunk because the SDK sets include_usage)
const stream = await calls.chatStream(
  client,
  {
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content: 'Count from 1 to 5.' }],
    max_tokens: 64,
  },
  { customer: 'acme-corporation' },
);
try {
  for await (const chunk of stream) {
    process.stdout.write(chunk.choices[0]?.delta?.content ?? '');
  }
} finally {
  await stream.close();
}
console.log('\nreported usage:', stream.usage?.usage);

await ug.close();
