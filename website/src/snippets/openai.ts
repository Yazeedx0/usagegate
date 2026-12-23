import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk'; // +
import { openai } from 'usagegate-sdk/openai'; // +

const client = new OpenAI();
const ug = new UsageGateClient({ // +
  serverUrl: 'http://127.0.0.1:8491', // +
  apiKey: process.env.USAGEGATE_API_KEY!, // +
  spoolDir: './spool', // +
}); // +

const reply = await openai(ug).chat( // +
  client, // +
  {
    model: 'gpt-4o-mini',
    max_tokens: 256,
    messages: [{ role: 'user', content: 'Explain compound interest.' }],
  },
  { tags: { project: 'ai-tutor' } }, // +
); // +
console.log(reply.choices[0]?.message.content);
await ug.close(); // +
