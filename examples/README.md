# UsageGate SDK examples

Every example's `main()` is executed in CI against the fake provider
(`packages/usagegate/tests/test_examples.py`). Run one for real with:

```bash
export USAGEGATE_URL=https://usagegate.internal USAGEGATE_API_KEY=ugk_...
export OPENAI_API_KEY=...            # or ANTHROPIC_API_KEY / GEMINI_API_KEY / GROQ_API_KEY
uv run python examples/openai_chat.py
```

| Example | Shows |
|---|---|
| `openai_chat.py` | guarded chat completion, tags, budget denial handling |
| `anthropic_stream.py` | guarded stream settled on exhaustion/close/failure |
| `gemini_async.py` | `AsyncClient` with google-genai |
| `compatible_provider.py` | registry provider (Groq) and a self-hosted vLLM server with a manual bound |
| `core_reserve.py` | core reserve/attempts/settle API |
| `budget_demo.py` | **$10 concurrent budget demo**: real SDK, server, PostgreSQL and poster, fake provider (no paid calls) |

The demo needs the same PostgreSQL as the test suite: Docker (a throwaway `postgres`
container is started and removed), or an existing server named by
`USAGEGATE_TEST_ADMIN_DSN`:

```bash
uv run python examples/budget_demo.py --threads 32 --calls 300 --rate 30
```
