import Anthropic from '@anthropic-ai/sdk';
import { UsageGateClient } from 'usagegate-sdk';
import { anthropic } from 'usagegate-sdk/anthropic';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});
const client = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });
const calls = anthropic(ug);

const reply = await calls.messages(
  client,
  {
    model: 'claude-3-5-haiku-latest',
    max_tokens: 128,
    messages: [{ role: 'user', content: 'Hello from TypeScript' }],
  },
  { customer: 'acme-corporation' },
);
console.log(reply.content);

const stream = await calls.messagesStream(
  client,
  {
    model: 'claude-3-5-haiku-latest',
    max_tokens: 128,
    messages: [{ role: 'user', content: 'Tell me a short joke' }],
  },
  { customer: 'acme-corporation' },
);
try {
  for await (const event of stream) {
    if (event.type === 'content_block_delta' && event.delta.type === 'text_delta') {
      process.stdout.write(event.delta.text);
    }
  }
} finally {
  await stream.close();
}
console.log('\nusage:', stream.usage?.usage);
await ug.close();
