# UsageGate TypeScript SDK examples

These examples use the public package (`usagegate-sdk` and its subpaths). Install the provider
packages you need; provider packages are optional and are never imported by the SDK itself.

Required environment variables for real calls:

```bash
export USAGEGATE_URL="http://localhost:8000"
export USAGEGATE_API_KEY="ugk_..."          # admit + ingest scopes
export OPENAI_API_KEY="..."                   # or ANTHROPIC_API_KEY / GEMINI_API_KEY / GROQ_API_KEY
```

| File | Shows |
|---|---|
| `basic.ts` | Core `quote`/`reserve`/`run`/`settle` against any provider call |
| `openai.ts` | Guarded OpenAI chat and streaming |
| `anthropic.ts` | Guarded Anthropic messages and streaming |
| `gemini.ts` | Guarded Google GenAI `generateContent` and streaming |
| `openai-compatible.ts` | Registered compatible provider (Groq) and manual bound (vLLM) |
| `vercel-ai-sdk.ts` | Vercel AI SDK middleware: generateText, streamText, structured output, tools, multi-step |
| `nextjs-route.ts` | Next.js App Router server route handler |
| `express-server.ts` | Express route with trusted per-request customer identity |
| `fastify-server.ts` | Fastify route plugin |
| `nestjs-service.ts` | NestJS injectable provider service |
| `customer-budgets.ts` | Per-customer scoped clients and concurrent identity isolation |
| `streaming.ts` | Stream exhaustion, early close and interrupted stream handling |
| `agent.ts` | Bounded multi-step agent with usagegate-guarded provider calls |
| `concurrent.ts` | Concurrent requests sharing one client and one budget hierarchy |
| `error-handling.ts` | Typed error handling for budget denial, fail-closed and spool failures |
| `crash-recovery.ts` | Graceful shutdown plus durable spool adoption on restart |

Run a provider example with `npx tsx examples/openai.ts` after installing `tsx` and your
provider SDK. To try without a live provider, point a provider SDK at a deterministic local
test server (the repository test suite does this) or use `basic.ts` with your own callable.
