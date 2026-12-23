<div align="center">

<img src="docs/assets/readme/hero.svg" alt="Animation: the words “Spend up to here” are squeezed against a limit. Of 1,000 calls at $1 each, 10 fit the budget and 990 bounce off." width="100%">

<h3>Control AI spending without a gateway.</h3>

<p>
Self-hosted budgets for OpenAI, Anthropic and Gemini calls.<br>
UsageGate reserves the money <em>before</em> a call leaves your app. When the budget is gone, the next call is refused.
</p>

<p>
  <a href="https://github.com/Yazeedx0/usagegate/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Yazeedx0/usagegate/actions/workflows/ci.yml/badge.svg?branch=development"></a>
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="Python 3.11 to 3.15" src="https://img.shields.io/badge/python-3.11--3.15-3776ab">
  <img alt="Node.js 22.13 or newer" src="https://img.shields.io/badge/node-%E2%89%A5%2022.13-339933">
  <img alt="Go 1.26" src="https://img.shields.io/badge/go-1.26-00add8">
  <img alt="Java 17 or newer" src="https://img.shields.io/badge/java-%E2%89%A5%2017-e76f00">
  <img alt="PostgreSQL 15 to 17" src="https://img.shields.io/badge/postgresql-15--17-4169e1">
  <a href="#status"><img alt="Status: v1.0 preview" src="https://img.shields.io/badge/status-v1.0%20preview-orange"></a>
</p>

<p>
  <a href="#try-it">Try it</a> ·
  <a href="#add-it-to-your-app">Add it to your app</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#self-host-it">Self-host it</a> ·
  <a href="#status">Status</a> ·
  <a href="docs/README.md">Docs</a>
</p>

<p>English · <a href="docs/i18n/README.zh.md">简体中文</a> · <a href="docs/i18n/README.ja.md">日本語</a> · <a href="docs/i18n/README.ko.md">한국어</a> · <a href="docs/i18n/README.es.md">Español</a> · <a href="docs/i18n/README.pt.md">Português</a> · <a href="README.fr.md">Français</a> · <a href="docs/i18n/README.de.md">Deutsch</a> · <a href="docs/i18n/README.ru.md">Русский</a> · <a href="docs/i18n/README.tr.md">Türkçe</a> · <a href="README.ar.md">العربية</a> · <a href="docs/i18n/README.hi.md">हिन्दी</a> · <a href="docs/i18n/README.id.md">Indonesia</a></p>

</div>

## Why

A customer has **$10** left. A thousand workers check the balance at the same moment, each sees $10, and each sends a $1 call. You just spent **$1,000**.

UsageGate checks and reserves in one PostgreSQL transaction, across every budget that applies. In the same situation, **10 calls go through and 990 are refused before they reach a provider**. That is a [test in this repository](docs/sdks/CONFORMANCE.md), run with Python and TypeScript clients at once.

- **No proxy.** Your app keeps its own provider client and keys. Prompts and responses never pass through UsageGate.
- **Budgets that nest.** Organization, project, team, customer, agent, session. A call needs room in all of them, or nothing is reserved.
- **Honest about uncertainty.** If a stream dies or a process crashes, the money stays held until there is evidence of what it cost.
- **Books you can audit.** An append-only double-entry ledger in whole billionths of a dollar. Corrections are new entries, never edits.
- **One dependency.** PostgreSQL. No Redis, Kafka or Kubernetes needed.

## Try it

You need Docker and [uv](https://docs.astral.sh/uv/). No API keys and no sign-up: the demo never calls a provider.

```bash
git clone https://github.com/Yazeedx0/usagegate && cd usagegate
uv run usagegate demo
```

This opens the console at `http://localhost:8491` with 90 days of synthetic data. The first run builds the image, so give it a few minutes. Then try to overspend a $10 budget with 1,000 calls:

```bash
uv run usagegate demo traffic --requests 1000 --budget 10
```

<img src="docs/assets/readme/demo.svg" alt="Terminal output of the command above: 10 calls allowed, 990 denied for insufficient capacity, 0 financial audit differences." width="100%">

<sub>Output of a real run, shortened where you see “…”.</sub>

Remove it all with `uv run usagegate demo --clean`.

![The UsageGate console, showing spend over 30 days, budget use and items that need attention. Demo data.](docs/assets/readme/overview.png)

## Add it to your app

Wrap the call you already make. You get back the provider's own response object.

**Python**

```python
import os

import usagegate
from openai import OpenAI

client = OpenAI()
ug = usagegate.Client(
    server_url="http://127.0.0.1:8491",
    api_key=os.environ["USAGEGATE_API_KEY"],
    spool_dir="./spool",  # local persistent disk
)

try:
    reply = ug.openai.chat(
        client,
        tags={"project": "ai-tutor"},
        model="gpt-4o-mini",
        max_tokens=256,
        messages=[{"role": "user", "content": "Explain compound interest."}],
    )
    print(reply.choices[0].message.content)
except usagegate.BudgetExceeded as exc:
    print(f"Refused, nothing was sent: {exc}")
```

<details>
<summary><strong>TypeScript</strong></summary>

```ts
import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const client = new OpenAI();
const ug = new UsageGateClient({
  serverUrl: 'http://127.0.0.1:8491',
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: './spool', // local persistent disk
});

const reply = await openai(ug).chat(
  client,
  {
    model: 'gpt-4o-mini',
    max_tokens: 256,
    messages: [{ role: 'user', content: 'Explain compound interest.' }],
  },
  { tags: { project: 'ai-tutor' } },
);
console.log(reply.choices[0]?.message.content);
await ug.close();
```

</details>

<details>
<summary><strong>Go</strong></summary>

```go
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"

	"github.com/openai/openai-go/v4"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
	"github.com/Yazeedx0/usagegate/sdks/go/ugopenai"
)

func main() {
	ctx := context.Background()
	ug, err := usagegate.New(usagegate.Config{
		ServerURL: "http://127.0.0.1:8491",
		APIKey:    os.Getenv("USAGEGATE_API_KEY"),
		SpoolDir:  "./spool",
	})
	if err != nil {
		log.Fatal(err)
	}
	defer ug.Close(ctx)

	options := ugopenai.Options(ug, usagegate.GuardOptions{})
	client := openai.NewClient(options...)
	ctx = usagegate.WithCall(ctx, usagegate.Call{
		ReserveOptions: usagegate.ReserveOptions{
			Tags: map[string]string{"project": "ai-tutor"},
		},
	})

	reply, err := client.Chat.Completions.New(ctx, openai.ChatCompletionNewParams{
		Model:               openai.ChatModelGPT4oMini,
		MaxCompletionTokens: openai.Int(256),
		Messages: []openai.ChatCompletionMessageParamUnion{
			openai.UserMessage("Explain compound interest."),
		},
	})
	var denied *usagegate.BudgetExceededError
	if errors.As(err, &denied) {
		log.Fatal("the budget is used up, and nothing was sent")
	}
	if err != nil {
		log.Fatal(err)
	}
	fmt.Println(reply.Choices[0].Message.Content)
}
```

</details>

**Java and Kotlin:** wrap your `openai-java` or `anthropic-java` client. The [Java and Kotlin guide](sdks/java/README.md) has complete examples.

**Agent frameworks:** in Python, `ug.guard(client)` returns a metered copy of your client to hand to the framework. It is [tested](testing/integrations) with OpenAI Agents, LangChain, LangGraph, Pydantic AI, LlamaIndex, Google ADK, CrewAI and Temporal.

> [!IMPORTANT]
> The Python packages are on PyPI: `pip install usagegate`. Nothing is published to npm, Maven Central or a container registry yet, so install the [TypeScript](sdks/typescript/README.md), [Go](sdks/go/README.md) and [Java](sdks/java/README.md) SDKs and build the server from a clone. The `@usagegate/sdk` package on npm is not ours.

| Provider | Calls | Python | TypeScript | Go | Java, Kotlin |
|---|---|:-:|:-:|:-:|:-:|
| OpenAI | Chat Completions, Responses, Embeddings | ✓ | ✓ | ✓ | ✓ |
| Anthropic | Messages | ✓ | ✓ | ✓ | ✓ |
| Google Gemini | `generateContent` | ✓ | ✓ | – | – |

Streaming is covered for all but embeddings. Python and TypeScript also work with [OpenAI-compatible endpoints](docs/PROVIDER_MATRIX.md), and TypeScript adds the Vercel AI SDK.

Read more: [Python](docs/SDK_GUIDE.md) · [TypeScript](sdks/typescript/README.md) · [Go](sdks/go/README.md) · [Java and Kotlin](sdks/java/README.md) · [Examples](examples/README.md)

## How it works

<img src="docs/assets/readme/flow.svg" alt="Animation: your app sends the prompt straight to the provider. Only price, tags and usage go to UsageGate, which holds the cost in the organization, project and customer budgets, then replaces the hold with the real cost." width="100%">

1. **Bound.** The SDK works out the most this call could cost.
2. **Reserve.** The server holds that amount in every matching budget, or refuses.
3. **Send.** The SDK records its intent on local disk, then calls the provider directly.
4. **Settle.** Real usage replaces the hold, and the difference is released.

If the server can't answer, the call isn't sent. UsageGate fails closed unless you [choose otherwise](docs/FAILURE_SEMANTICS.md#4-failure-policies-and-overshoot-bounds) for a budget.

### What the limit depends on

A limit holds when calls go through the SDK, the price bound is right, and the database and local spool keep what they acknowledged. Code that skips the SDK skips the limit. The [failure semantics](docs/FAILURE_SEMANTICS.md) give the exposure for each case.

### Is it for you?

| You want | Use |
|---|---|
| Hard limits in code you own, with traffic staying direct | **UsageGate** |
| Central routing, shared credentials or traffic inspection | An LLM gateway |
| Traces and cost reports after the fact | An observability tool |

### Compared with LiteLLM

LiteLLM is a mature AI gateway, and it has budgets too. By default it also [reserves the estimated cost](https://docs.litellm.ai/docs/proxy/budget_reservation) before each call. The difference is where calls go, and what happens when the cost is unknown.

| | LiteLLM proxy | UsageGate |
|---|---|---|
| Path of a call | Through the proxy | Straight to the provider |
| A call that times out after it was sent | Failed requests settle at $0 | Stays counted until there is evidence of the cost |
| Room left, but less than the call needs | Admitted with a smaller hold, unless [fail-closed](https://docs.litellm.ai/docs/proxy/fail_closed_budgets) is on | Refused |
| Where reservations live | Counters shared through Redis | A PostgreSQL transaction |
| Budget system unreachable | Admitted on the spend it can still read, unless fail-closed is on | Refused, unless you opt in to leases or fail-open |
| Code that skips it | Can be blocked, if only the proxy has the provider keys | Not limited |
| Routing, fallbacks, caching, shared keys | Yes | No |
| Maturity | Widely used | Preview |

**Choose LiteLLM** if you want one gateway for many models, or need a mature tool today.
**Choose UsageGate** if calls must go straight to the provider, and an unanswered call must not be recorded as free.

That caution has a price: a failed call that was in fact free, such as a rate-limit error, also uses up budget until it is resolved.

<sub>From LiteLLM's documentation, checked 22 December 2026. We haven't benchmarked the two against each other. Spotted a mistake? Please open an issue.</sub>

## Self-host it

Docker Compose is the main install: one image, one PostgreSQL. The installer generates the secrets, runs migrations and starts the console:

```bash
./install.sh
```

`usagegate doctor` checks the result, and `backup`, `restore` and `upgrade` are built in. To use your own PostgreSQL, see the [deployment guide](docs/DEPLOYMENT.md). There is also a Helm chart, but it is experimental and has never run on a real cluster.

## Status

**v1.0 preview.** It works end to end, but it hasn’t been proven in production.

| Works today | Not there yet |
|---|---|
| Atomic nested budgets and customer plans | Published packages and images |
| Python, TypeScript, Go and Java/Kotlin SDKs | Strict mode: it needs a verified price bound, and no provider has one yet |
| Ledger, settlement and reconciliation | Benchmarks on server hardware |
| Console, alerts and management API | Benchmarks for client leases |
| Backup, restore and upgrade commands | An external security review |
| Opt-in client leases and fail-open (Python, TypeScript) | |

**Measured on a laptop, with fake providers:**

- 5,000 of 5,000 killed processes left the books as the specification says ([method](docs/benchmarks/B5_CRASHES.md))
- 0 of 63,172 acknowledged reservations were lost in database failover, with synchronous replication ([method](docs/benchmarks/B4_FAILOVER.md))
- A guarded call adds 36.7 ms at the 99th percentile. The target is 15 ms, so **this one misses** ([method](docs/benchmarks/B9_OVERHEAD.md))

## Documentation

| | |
|---|---|
| **Build** | [Python SDK](docs/SDK_GUIDE.md) · [TypeScript SDK](sdks/typescript/README.md) · [Go SDK](sdks/go/README.md) · [Java and Kotlin SDK](sdks/java/README.md) · [Management API](docs/MANAGEMENT_API.md) |
| **Run** | [Deployment](docs/DEPLOYMENT.md) · [Operations](docs/BACKEND_OPERATIONS.md) · [Backup and restore](docs/deployment/BACKUP_RESTORE.md) |
| **Understand** | [Architecture](docs/ARCHITECTURE.md) · [Financial invariants](docs/FINANCIAL_INVARIANTS.md) · [Failure semantics](docs/FAILURE_SEMANTICS.md) |
| **Money** | [Pricing](docs/PRICING.md) · [Providers](docs/PROVIDERS.md) · [Reconciliation](docs/RECONCILIATION.md) |

## Contributing

Bug reports, provider fixes and documentation are all welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, the checks, and the rules for code that touches money.

Found a security problem? Please don't open a public issue. [Report it privately](https://github.com/Yazeedx0/usagegate/security/advisories/new).

## License

[Apache-2.0](LICENSE). See also [NOTICE](NOTICE).
