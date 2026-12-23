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

const stream = await calls.chatStream(client, {
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'Tell me a long story' }],
  max_tokens: 512,
});
try {
  for await (const chunk of stream) {
    const text = chunk.choices[0]?.delta?.content ?? '';
    process.stdout.write(text);
    if (text.includes('.')) {
      // An early close reports what was counted so far. The server keeps the rest uncertain.
      break;
    }
  }
} finally {
  await stream.close();
}
console.log('\nstream usage:', stream.usage?.usage, stream.usage?.stream);

// Client cancellation propagates as an AbortError and records the attempt uncertain.
const controller = new AbortController();
const cancelled = await calls.chatStream(
  client,
  { model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hi' }], max_tokens: 64 },
  { signal: controller.signal },
);
controller.abort();
await cancelled.close();
await ug.close();
