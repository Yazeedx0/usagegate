import { GoogleGenAI } from '@google/genai';
import { UsageGateClient } from 'usagegate-sdk';
import { google } from 'usagegate-sdk/google';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});
const client = new GoogleGenAI({ apiKey: process.env.GEMINI_API_KEY });
const calls = google(ug);

const response = await calls.generateContent(
  client,
  {
    model: 'gemini-2.5-flash',
    contents: 'Hello from TypeScript',
    config: { maxOutputTokens: 128, thinkingConfig: { thinkingBudget: 0 } },
  },
  { customer: 'acme-corporation' },
);
console.log(response.text);

const stream = await calls.generateContentStream(client, {
  model: 'gemini-2.5-flash',
  contents: 'Count to five',
  config: { maxOutputTokens: 128, thinkingConfig: { thinkingBudget: 0 } },
});
try {
  for await (const chunk of stream) process.stdout.write(chunk.text ?? '');
} finally {
  await stream.close();
}
console.log('\nusage:', stream.usage?.usage);
await ug.close();
