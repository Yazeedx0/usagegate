import Fastify from 'fastify';
import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
  tags: { service: 'fastify-example' },
});
const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);
const app = Fastify();

app.post('/chat', async (request, reply) => {
  const body = request.body as { messages: Array<{ role: string; content: string }> };
  const customer = (request as typeof request & { user?: { customerId: string } }).user?.customerId ?? 'anonymous';
  try {
    const response = await calls.chat(
      provider,
      { model: 'gpt-4o-mini', messages: body.messages, max_tokens: 256 },
      { customer, tags: { route: 'chat' } },
    );
    return { message: response.choices[0]?.message.content };
  } catch (error) {
    return reply.code(402).send({ error: error instanceof Error ? error.name : 'error' });
  }
});

await app.listen({ port: 3000 });
