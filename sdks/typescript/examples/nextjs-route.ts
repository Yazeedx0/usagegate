// app/api/chat/route.ts (Next.js App Router, server runtime only)
import { streamText, wrapLanguageModel } from 'ai';
import { openai as openaiProvider } from '@ai-sdk/openai';
import { UsageGateClient } from 'usagegate-sdk';
import { usagegateMiddleware } from 'usagegate-sdk/vercel';
import { authenticateRequest } from './auth'; // your trusted application auth

export const runtime = 'nodejs'; // durable SQLite spool requires the Node.js runtime

// One client per server process; keep the spool on a persistent volume.
const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});

export async function POST(request: Request) {
  const { customerId, messages } = await authenticateRequest(request);
  const scopedModel = wrapLanguageModel({
    model: openaiProvider('gpt-4o-mini'),
    middleware: usagegateMiddleware(ug, {
      tags: { surface: 'next-chat' },
      customer: customerId,
    }),
  });
  const result = streamText({
    model: scopedModel,
    system: 'You are a concise assistant.',
    messages,
    maxOutputTokens: 512,
    abortSignal: request.signal,
  });
  return result.toTextStreamResponse();
}
