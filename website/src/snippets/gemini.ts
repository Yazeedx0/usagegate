import { GoogleGenAI } from '@google/genai';
import { UsageGateClient } from 'usagegate-sdk'; // +
import { google } from 'usagegate-sdk/google'; // +

const client = new GoogleGenAI({ apiKey: process.env.GEMINI_API_KEY });
const ug = new UsageGateClient({ // +
  serverUrl: 'http://127.0.0.1:8491', // +
  apiKey: process.env.USAGEGATE_API_KEY!, // +
  spoolDir: './spool', // +
}); // +

const reply = await google(ug).generateContent( // +
  client, // +
  {
    model: 'gemini-2.5-flash',
    contents: 'Explain compound interest.',
    config: { maxOutputTokens: 256 },
  },
  { tags: { project: 'ai-tutor' } }, // +
); // +
console.log(reply.text);
await ug.close(); // +
