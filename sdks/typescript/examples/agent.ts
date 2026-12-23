import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});
const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);

async function runAgent(customerId: string, goal: string, maxSteps = 5) {
  const messages: Array<{ role: 'system' | 'user' | 'assistant'; content: string }> = [
    { role: 'system', content: 'You are a tool-using agent. Answer concisely.' },
    { role: 'user', content: goal },
  ];
  for (let step = 0; step < maxSteps; step += 1) {
    // Each provider call is independently admitted, bounded and durably accounted.
    const reply = await calls.chat(
      provider,
      { model: 'gpt-4o-mini', messages, max_tokens: 512 },
      { customer: customerId, tags: { agent: 'bounded', step: String(step) } },
    );
    const content = reply.choices[0]?.message.content ?? '';
    messages.push({ role: 'assistant', content });
    if (content.includes('FINAL')) return content;
    messages.push({ role: 'user', content: 'Continue or answer FINAL: ...' });
  }
  throw new Error('agent step limit exceeded');
}

console.log(await runAgent('customer-a', 'Summarize UsageGate in one sentence'));
await ug.close();
