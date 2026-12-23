const args = JSON.parse(process.argv[2] ?? '{}');
const entry = new URL('../../dist/index.js', import.meta.url).href;
const mod = await import(entry);
const ug = new mod.UsageGateClient({
  serverUrl: args.serverUrl,
  apiKey: 'test-key',
  spoolDir: args.spoolDir,
  ship: args.mode === 'leased',
  clientLeases: args.mode === 'leased',
});
const bound = mod.Bound.manual({
  nano: 1_000_000n,
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
});
if (args.mode === 'leased') {
  // Nothing is shipped before the crash: keep the first batch from being sent.
  ug.runtime.shipperStopped = true;
  await ug.start();
  const tags = { team: 'a' };
  ug.runtime.leases.claim(tags, bound.holdNano, bound.quality); // first use: asks for a lease
  while (ug.enforcementStatus().leases === 0) await new Promise((resolve) => setImmediate(resolve));
  const settled = await ug.reserve(bound, { tags }).open();
  await settled.run(async () => 'ok');
  await settled.settle(null);
  const interrupted = await ug.reserve(bound, { tags }).open();
  await ug.reserve(bound, { tags }).open(); // claimed in memory only
  await interrupted.run(async () => {
    process.stdout.write(JSON.stringify({ instanceId: ug.runtime.instanceId }) + '\n', () => {
      process.kill(process.pid, 'SIGKILL');
    });
    await new Promise(() => {});
  });
}
const reservation = ug.reserve(bound, {
  tags: { child: args.tag ?? 'crash' },
  customer: args.customer ?? 'cust-crash',
});
await reservation.open();
const instanceId = ug.runtime.instanceId;
if (args.mode === 'settled') {
  await reservation.run(async () => 'ok');
  const usage = new mod.UsageRecord({
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
    status: 'complete',
    confirmed: { 'input.text': 10, 'output.text': 5 },
    attributes: { service_tier: 'default' },
    source: 'response',
  });
  await reservation.settle(usage, { providerRequestId: 'req_child' });
  process.stdout.write(JSON.stringify({ instanceId, reservationId: reservation.reservationId, mode: 'settled' }) + '\n');
  // Crash without close/flush: facts remain in the spool and must be adopted.
  process.exit(0);
}
process.stdout.write(JSON.stringify({ instanceId, reservationId: reservation.reservationId, mode: 'waiting' }) + '\n');
process.exit(0);
