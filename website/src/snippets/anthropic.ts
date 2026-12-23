import Anthropic from '@anthropic-ai/sdk';
import { UsageGateClient } from 'usagegate-sdk'; // +
import { anthropic } from 'usagegate-sdk/anthropic'; // +

const client = new Anthropic();
const ug = new UsageGateClient({ // +
  serverUrl: 'http://127.0.0.1:8491', // +
  apiKey: process.env.USAGEGATE_API_KEY!, // +
  spoolDir: './spool', // +
}); // +

const reply = await anthropic(ug).messages( // +
  client, // +
  {
    model: 'claude-haiku-4-5',
    max_tokens: 256,
    messages: [{ role: 'user', content: 'Explain compound interest.' }],
  },
  { tags: { project: 'ai-tutor' } }, // +
); // +
console.log(reply.content);
await ug.close(); // +
