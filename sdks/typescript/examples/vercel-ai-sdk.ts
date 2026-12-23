import { Output, generateText, jsonSchema, stepCountIs, streamText, tool, wrapLanguageModel } from 'ai';
import { openai as openaiProvider } from '@ai-sdk/openai';
import { UsageGateClient } from 'usagegate-sdk';
import { usagegateMiddleware } from 'usagegate-sdk/vercel';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});

const model = wrapLanguageModel({
  model: openaiProvider('gpt-4o-mini'),
  middleware: usagegateMiddleware(ug, { tags: { surface: 'vercel-example' } }),
});

// generateText
const { text } = await generateText({ model, prompt: 'Say hello', maxOutputTokens: 64 });
console.log(text);

// streamText
const streamed = streamText({ model, prompt: 'Count to five', maxOutputTokens: 64 });
for await (const delta of streamed.textStream) process.stdout.write(delta);
console.log();

// Structured output
const { output } = await generateText({
  model,
  prompt: 'Return a short greeting and count',
  maxOutputTokens: 128,
  output: Output.object({
    schema: jsonSchema<{ greeting: string; count: number }>({
      type: 'object',
      properties: { greeting: { type: 'string' }, count: { type: 'number' } },
      required: ['greeting', 'count'],
    }),
  }),
});
console.log(output);

// Tool calling and multi-step agent execution (each step is metered separately)
const agentResult = await generateText({
  model,
  prompt: 'Look up the order status for order 42',
  maxOutputTokens: 256,
  maxRetries: 2, // AI SDK retries execute above the middleware and are each metered
  tools: {
    orderStatus: tool({
      description: 'Look up an order status',
      inputSchema: jsonSchema<{ orderId: string }>({
        type: 'object',
        properties: { orderId: { type: 'string' } },
        required: ['orderId'],
      }),
      execute: async ({ orderId }) => ({ orderId, status: 'shipped' }),
    }),
  },
  stopWhen: stepCountIs(4),
});
console.log(agentResult.text);

await ug.close();
