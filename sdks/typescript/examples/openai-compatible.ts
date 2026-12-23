import OpenAI from 'openai';
import { Bound, UsageGateClient } from 'usagegate-sdk';
import { providerCalls } from 'usagegate-sdk/compatible';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});

// A registry provider that speaks OpenAI Chat Completions (provisional compatibility).
const groq = new OpenAI({
  apiKey: process.env.GROQ_API_KEY,
  baseURL: 'https://api.groq.com/openai/v1',
});
const groqReply = await providerCalls(ug, 'groq').chat(groq, {
  model: 'llama-3.3-70b-versatile',
  messages: [{ role: 'user', content: 'Hello' }],
  max_tokens: 64,
});
console.log(groqReply.choices[0]?.message.content);

// Self-hosted runtime without catalog prices: provide an explicit provisional bound.
const local = new OpenAI({ apiKey: 'unused', baseURL: 'http://localhost:8000/v1' });
const vllm = providerCalls(ug, 'vllm');
const bound = Bound.manual({
  nano: 2_000_000n,
  provider: 'vllm',
  api: 'chat.completions',
  model: 'my-llama',
});
const localReply = await vllm.chat(
  local,
  { model: 'my-llama', messages: [{ role: 'user', content: 'Hello' }], max_tokens: 64 },
  { bound },
);
console.log(localReply.choices[0]?.message.content);
await ug.close();
