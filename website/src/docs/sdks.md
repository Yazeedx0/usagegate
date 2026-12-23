---
title: SDKs
summary: What each SDK supports, what it needs, and how to install it today.
---

There are official SDKs for Python, TypeScript, Go and Java/Kotlin. All four follow the same rules: reserve before sending, write a durable record before sending, settle with what the provider reported, and fail closed by default. They use the provider's official client, with its own retries turned off, so no hidden retry can be billed without a hold.

## Install

The Python packages are on PyPI. TypeScript, Go and Java install from a clone of the repository. The `@usagegate/sdk` package on npm is not ours.

<div class="dl" data-lang="python">

```sh
pip install "usagegate[openai]"
```

Python 3.11 or newer. Provider clients are optional extras: `openai`, `anthropic` and `google-genai`.

</div>
<div class="dl" data-lang="typescript">

```sh
cd sdks/typescript && npm ci && npm run build && npm pack
```

Node 22.13 or newer, from the `usagegate-sdk` package. Provider packages are optional peers: `openai`, `@anthropic-ai/sdk` and `@google/genai`. There is no browser or Edge build, because the spool needs a Node worker and a local disk.

</div>
<div class="dl" data-lang="go">

The module path is `github.com/Yazeedx0/usagegate/sdks/go`. It needs Go 1.26. `go get` works only once the repository is public. Until then, use a `replace` directive that points at your clone, as `sdks/go/examples` does.

</div>

**Java and Kotlin** need Java 17 or later, on Linux or macOS. Build the SDK into your local Maven repository with Maven 3.9 or later:

```sh
cd sdks/java
mvn -pl :usagegate-openai,:usagegate-anthropic -am -DskipTests -Dmaven.javadoc.skip=true install
```

It works with the official `openai-java` and `anthropic-java` clients. The [Java and Kotlin guide](https://github.com/Yazeedx0/usagegate/blob/development/sdks/java/README.md) has the dependency to add, examples and limits.

The switch in the header picks Python, TypeScript or Go for the code examples on this site. Java and Kotlin examples are in `sdks/java/examples`.

## What each SDK supports

| Feature | Python | TypeScript | Go | Java and Kotlin |
|---|---|---|---|---|
| OpenAI | Yes | Yes | Yes (`ugopenai`) | Yes (`usagegate-openai`) |
| Anthropic | Yes | Yes | Yes (`uganthropic`) | Yes (`usagegate-anthropic`) |
| Gemini | Yes | Yes | Not guarded. Use `Reserve` and `Settle` yourself. | Not guarded. Use `reserve` yourself. |
| Streaming | Yes | Yes | Yes. Always close the stream. | Yes. Always close the stream. |
| Client leases and `fail_open` | Yes, opt in | Yes, opt in | No. Always fails closed. | No. Always fails closed. |
| Management API | Yes | Yes | No. Use HTTP or another SDK. | No. Use HTTP or another SDK. |
| Custom calls | Yes | Yes | Yes (`ug.Transport`, `ug.Reserve`) | Yes (`reserve`) |

## Errors you will meet

The same four situations exist in every SDK. In all of them, that attempt was not sent.

| Situation | Python and TypeScript | Go | Java and Kotlin |
|---|---|---|---|
| A budget has no room | `BudgetExceeded` | `BudgetExceededError` | `BudgetExceededException` |
| No honest maximum exists for the request (no output cap, or no price) | `UnboundedRequest` | `pricing.UnboundedError` | `UnboundedRequestException` |
| The server did not answer in time | `EnforcementUnavailable` | `EnforcementUnavailableError` | `EnforcementUnavailableException` |
| The local disk cannot record the attempt | `SpoolUnavailable` | `SpoolError` | `SpoolUnavailableException` |

For a provider endpoint they cannot meter, such as batches or files, Go returns `UnguardedRequestError` and Java throws `UnguardedRequestException`. See [Troubleshooting](/docs/troubleshooting) for what to do about each one.

## Agent frameworks

An agent framework calls the provider client itself. In Python, `ug.guard()` returns a copy of your client to give to the framework. Each model call through the copy is reserved and recorded, retries too. A denied call raises `BudgetExceeded` before the request is sent. `usagegate.tags()` adds tags to every call inside the block, so you can give each agent its own budget.

```python
import usagegate
import openai

ug = usagegate.AsyncClient()
api = ug.guard(openai.AsyncOpenAI())  # give this client to the framework

with usagegate.tags(agent="triage"):
    await api.chat.completions.create(
        model="gpt-4o-mini",
        max_tokens=500,
        messages=[{"role": "user", "content": "hi"}],
    )
```

- Set an output limit in the framework, for example `max_tokens`. UsageGate refuses a call that has no upper cost.
- Calls through your original client are not counted.

The [Python guide](https://github.com/Yazeedx0/usagegate/blob/development/docs/SDK_GUIDE.md#agent-frameworks) lists where the guarded client goes in the OpenAI Agents SDK, LangChain, LangGraph, Pydantic AI, LlamaIndex and Google ADK, with the tested versions. For the Vercel AI SDK in TypeScript, see the [TypeScript guide](https://github.com/Yazeedx0/usagegate/blob/development/sdks/typescript/README.md#vercel-ai-sdk).

## Versions that are tested

The provider client ranges each SDK is tested against are listed in the [compatibility matrix](https://github.com/Yazeedx0/usagegate/blob/development/docs/sdks/COMPATIBILITY.md). Outside those ranges the SDK still tries to work, but nothing has been checked.
