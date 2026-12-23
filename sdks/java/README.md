# UsageGate for Java and Kotlin

Enforces UsageGate budgets in JVM programs without a gateway. Requests go directly to the provider. Before each one, the SDK reserves its worst-case cost on your UsageGate server and writes a durable dispatch record; afterwards it reports the usage counters of the provider, and the server settles the cost.

It works with the official [openai-java](https://github.com/openai/openai-java) and [anthropic-sdk-java](https://github.com/anthropics/anthropic-sdk-java) SDKs, and with calls you describe yourself.

## Requirements

- Java 17 or later (tested on 17 and 25)
- Linux or macOS
- A running UsageGate server and an API key for it. **Upgrade the server before the SDK**: servers from before measured admissions are refused with an `IncompatibleServerException`. A newer server keeps working with older SDKs.
- A directory on a local disk that is kept across restarts

## Install

**Nothing is published to Maven Central yet.** Build the SDK and install it into your local Maven repository. This needs Maven 3.9 or later:

```sh
cd sdks/java
mvn -pl :usagegate-openai,:usagegate-anthropic -am -DskipTests -Dmaven.javadoc.skip=true install
```

Then add the module for your provider, next to the provider's own SDK:

```xml
<dependency>
  <groupId>io.github.yazeedx0</groupId>
  <artifactId>usagegate-openai</artifactId>
  <version>0.1.0</version>
</dependency>
<dependency>
  <groupId>com.openai</groupId>
  <artifactId>openai-java</artifactId>
  <version>5.10.0</version>
</dependency>
```

| Artifact | Content |
|---|---|
| `usagegate` | Client, guard, reservations. Dependencies: `sqlite-jdbc` and the JSpecify annotations. |
| `usagegate-openai` | Guards clients of `openai-java` (tested with 5.10.0) |
| `usagegate-anthropic` | Guards clients of `anthropic-java` (tested with 3.26.0) |

## Quick start

Create one `UsageGate` for the process, share it, and close it at the end:

```java
UsageGateConfig config = UsageGateConfig.builder(
                System.getenv("USAGEGATE_URL"),
                System.getenv("USAGEGATE_API_KEY"),
                Path.of("/var/lib/myapp/usagegate"))
        .build();
UsageGate usageGate = UsageGate.open(config);
```

### OpenAI

```java
// Tags select the budgets that apply.
Guard guard = usageGate.guard()
        .withOptions(ReserveOptions.tags(Map.of("team", "search")).withCustomer("cust-A"));
OpenAIClient client = UsageGateOpenAI.wrap(OpenAIOkHttpClient.fromEnv(), guard);

ChatCompletion completion = client.chat()
        .completions()
        .create(ChatCompletionCreateParams.builder()
                .model("gpt-4o-mini")
                .maxCompletionTokens(100)
                .addUserMessage("Say hello.")
                .build());
```

### Anthropic, with a stream

```java
AnthropicClient client = UsageGateAnthropic.wrap(AnthropicOkHttpClient.fromEnv(), usageGate.guard());

MessageCreateParams message = MessageCreateParams.builder()
        .model("claude-3-5-haiku-latest")
        .maxTokens(100)
        .addUserMessage("Say hello.")
        .build();
try (StreamResponse<RawMessageStreamEvent> events = client.messages().createStreaming(message)) {
    events.stream()
            .flatMap(event -> event.contentBlockDelta().stream())
            .flatMap(event -> event.delta().text().stream())
            .forEach(delta -> System.out.print(delta.text()));
}
```

Wrapping is cheap and shares the connections of the original client, so you can wrap one client for each customer. The original client stays usable, but calls through it are not metered. Close only the original client. The asynchronous clients are wrapped in the same way.

[examples/](examples) has complete programs. They can run against a local server instead of the paid APIs; see `OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` in their sources.

## Kotlin

The same artifacts work from Kotlin. The API has nullness annotations, so passing `null` where it is not allowed does not compile. Tested with Kotlin 2.5.0.

```kotlin
val client = UsageGateAnthropic.wrap(AnthropicOkHttpClient.fromEnv(), usageGate.guard())
client.messages().createStreaming(message).use { events ->
    for (event in events.stream()) {
        event.contentBlockDelta().flatMap { it.delta().text() }.ifPresent { print(it.text()) }
    }
}
```

There are no coroutine helpers. Asynchronous calls return a `CompletableFuture`.

## What the SDK does, and what the server does

The server has the prices, and computes every bound and every cost. The SDK contains no prices.

| | |
|---|---|
| The SDK measures each request in your process | bytes of text, number of messages and tools, output limit, service tier |
| The server computes the bound | from the measurement and its active prices, in the same round trip as the admission |
| The SDK collects what the provider reports | usage counters and how a stream ended, exactly as they came |
| The server computes the cost | and decides whether the counters prove it exactly, in part or not at all |

Prompts, completions, tool definitions, headers and keys never leave your process, except to the provider.

**Prices of your own** are set on the server, once for all SDKs. `Settled.outcome()` is therefore `REPORTED` for a guarded call, without an amount. The dashboard and the management API have the cost.

**To see a bound without a call**, ask the server with `UsageGate.quote(provider, api, body)`. This is a network request, with the same retries and time limit as an admission. It reserves nothing, and no guarded call needs it.

## What is metered

| Provider | `POST` endpoints | Streaming |
|---|---|---|
| OpenAI | `/chat/completions`, `/responses`, `/embeddings` | yes, except embeddings |
| Anthropic | `/messages` | yes |

- **Everything else is refused.** Other endpoints, such as batches, files and token counting, throw an `UnguardedRequestException` and are not sent. `Guard.withUnmetered` allows chosen requests; UsageGate does not see their cost.
- **Other hosts** need `Guard.withHost`, which says whose API and prices they use.
- **Requests without a computable bound** are refused, for example one with an unknown model. `Guard.withBound` sets a bound of your own.

## What to expect in your code

- **Always close streams.** A stream is settled when it ends or is closed. If it is neither, the hold stays until it expires, and then counts as uncertain.
- **Chat streams have one more chunk.** OpenAI reports usage in a stream only on request, so the guard sets `stream_options.include_usage`. The last chunk then has no choices. If you set `include_usage` to false, the cost of the stream is uncertain.
- **UsageGate does the retries**, 2 by default (`Guard.withMaxRetries`). Each attempt may be billed, so each has its own record. Do not turn the retries of the provider SDK on again. A stream is never retried once its response has started.

## When something fails

The SDK fails closed: if it cannot enforce the budget, it does not send the request.

**When a budget is used up**, the call throws `BudgetExceededException`:

```java
try {
    client.chat().completions().create(params);
} catch (BudgetExceededException e) {
    System.err.println("The budget is used up, and the request was not sent: " + e.getMessage());
}
```

**When the UsageGate server is down**, new calls are retried for up to 10 seconds (`admissionTimeout`) and then throw `EnforcementUnavailableException`. Calls that were already admitted can finish. Their facts stay on disk and are shipped when the server is back.

| Exception | Meaning |
|---|---|
| `BudgetExceededException` | A budget denied the call. |
| `EnforcementUnavailableException` | The server did not decide in time. |
| `AdmissionRejectedException` | The server refused the request, for example because of a bad API key. |
| `SpoolUnavailableException` | The dispatch record could not be written, for example because the spool is full. |
| `UnboundedRequestException` | The cost cannot be bounded, or not well enough for a strict client. `reasons()` says why. |
| `IncompatibleServerException` | The server is older than this SDK needs. Upgrade the server. |
| `UnguardedRequestException` | The request cannot be metered. |

When a guarded call throws one of these, that attempt was not sent. An earlier attempt of the same call may have been. Exceptions of the provider SDKs keep their types. From an asynchronous call, all of them arrive through its future.

If the cost of a sent request is unknown (timeout, cancellation, broken stream, crash), it is recorded as uncertain. It is never recorded as zero.

### The spool

Facts are stored in SQLite files under `java/` in the spool directory, with a full disk flush for each commit, and shipped in the background. A dispatch record is on disk before the request is sent. The files contain ids, tags, usage counters and error types, but no prompts, completions or keys. Records of older SDK releases are shipped unchanged.

Several processes can share a directory. When a process dies, the next one that uses the directory ships what it left, and releases the reservations that provably were not sent. Files of the other UsageGate SDKs are left alone. Problems that no call reports go to `UsageGateConfig.Builder.onError`, by default a log.

## Custom providers

For a call that the guard does not know, choose the bound yourself and report the usage:

```java
// The most that one attempt can cost. Provider, API and model name the prices that the server settles with.
Bound bound = Bound.manual(Money.fromUsd("0.01"), Usage.OPENAI, Usage.CHAT_COMPLETIONS, "gpt-4o-mini");
try (Reservation reservation = usageGate.reserve(bound, ReserveOptions.tags(Map.of("team", "search")))) {
    HttpResponse<String> response = reservation.run(RetryProfile.OPENAI, 2, attempt -> {
        HttpResponse<String> answer = http.send(request, HttpResponse.BodyHandlers.ofString());
        if (answer.statusCode() != 200) {
            throw new ProviderException(
                    Failure.response(answer.statusCode(), answer.headers(), "http_error", null), null);
        }
        return answer;
    });
    reservation.settle(Settlement.of(usageOf(response))); // your code reads a UsageRecord from the response
}
```

[CustomProvider.java](examples/src/main/java/io/github/yazeedx0/usagegate/examples/CustomProvider.java) is the complete program.

If the provider uses the request and response format of OpenAI, Anthropic or Gemini, the SDK can do both parts:

```java
Bound bound = Bound.measured(Usage.GOOGLE, Usage.GENERATE_CONTENT, requestBody); // the server computes the amount
// ...
reservation.settle(Settlement.of(Usage.fromResponse(Usage.GOOGLE, Usage.GENERATE_CONTENT, responseBody)));
```

`Usage.stream` does the same for the events of a stream.

## Limits

- **Linux and macOS only.** On other systems, `UsageGate.open` throws a `SpoolUnavailableException`. Android and GraalVM native images are not tested.
- **No client leases and no `fail_open`.** Every call needs a decision from the server, also for budgets whose policy would allow more during an outage.
- **No ephemeral spool.** The spool directory must survive restarts. Locks and flushes are only reliable on local disks.
- **Strict budgets need verified prices.** Those that a server ships are not verified by the provider, so strict budgets, `strict(true)` and `Guard.withStrict` refuse every call until the server has verified prices. A bound from `Bound.manual` is never verified.
- **No Gemini guard.** Calls to Gemini need `UsageGate.reserve` with `Bound.measured`.
- **No batches, Realtime API or WebSockets.**
- **No management API.** Use the Python or TypeScript SDK, or HTTP.
- **Responses that are not streamed are read into memory** before you get them, to settle them first.
- **Cancelling an OpenAI future does not stop the request.** The OpenAI SDK does not pass the cancellation on, with or without UsageGate. The provider may bill the call, and its cost is still settled. Cancelling an Anthropic future does stop it; its cost is then uncertain.
- **Asynchronous calls occupy a thread** until the provider answers. The default is up to 256 threads; `UsageGateConfig.Builder.asyncExecutor` changes that.
- **Java 24 and later print a warning** about native access, because `sqlite-jdbc` loads a native library. Start Java with `--enable-native-access=ALL-UNNAMED` to silence it.

## Development

You need Docker, but no Java or Maven installation:

```sh
sdks/java/scripts/jdk.sh scripts/check.sh                    # format, static analysis, tests, javadoc, packaging
JAVA_VERSION=17 sdks/java/scripts/jdk.sh scripts/check.sh    # the same on Java 17, without static analysis and javadoc
uv run pytest testing/cross_language/java                    # with the real server and PostgreSQL
```

The tests run the fixtures in `contracts/conformance` that concern this SDK. Prices and bounds are tested with the server.

License: Apache-2.0.
