import { UsageGateClient, installGracefulShutdown } from 'usagegate-sdk';
import OpenAI from 'openai';
import { openai } from 'usagegate-sdk/openai';

// Point every process (including the one after a crash) at the same local persistent volume.
const spoolDir = process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool';
const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir,
});
const disposeShutdown = installGracefulShutdown(ug, { timeoutMs: 10_000 });

// On startup the spool worker adopts orphaned spools left by crashed predecessors, ships
// their facts, and converts waiting reservations into release evidence.
await ug.start();

const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
try {
  await openai(ug).chat(provider, {
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content: 'hello' }],
    max_tokens: 64,
  });
} finally {
  // flush() ships with a bound; close() also stops the shipper and removes drained spools.
  const flushed = await ug.flush(10_000);
  if (!flushed) console.warn('facts remain on disk; a successor process will adopt the spool');
  disposeShutdown();
  await ug.close(10_000);
}
