import express from 'express';
import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
  tags: { service: 'express-example' },
});
const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);
const app = express();
app.use(express.json());

app.post('/chat', async (req, res) => {
  // customerId must come from your trusted session/auth middleware, not from req.body.
  const customerId = String(req.user?.customerId ?? 'anonymous');
  try {
    const reply = await calls.chat(
      provider,
      {
        model: 'gpt-4o-mini',
        messages: req.body.messages,
        max_tokens: 256,
      },
      { customer: customerId, signal: AbortSignal.timeout(60_000) },
    );
    res.json({ message: reply.choices[0]?.message.content });
  } catch (error) {
    res.status(402).json({ error: error instanceof Error ? error.name : 'error' });
  }
});

app.listen(3000);
