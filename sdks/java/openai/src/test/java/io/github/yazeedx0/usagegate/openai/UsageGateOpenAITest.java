package io.github.yazeedx0.usagegate.openai;

import static io.github.yazeedx0.usagegate.testkit.FakeProvider.json;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.sse;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.stream;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.openai.client.OpenAIClient;
import com.openai.client.OpenAIClientAsync;
import com.openai.client.okhttp.OpenAIOkHttpClient;
import com.openai.client.okhttp.OpenAIOkHttpClientAsync;
import com.openai.core.RequestOptions;
import com.openai.core.http.AsyncStreamResponse;
import com.openai.core.http.HttpClient;
import com.openai.core.http.HttpRequest;
import com.openai.core.http.HttpResponse;
import com.openai.core.http.StreamResponse;
import com.openai.errors.BadRequestException;
import com.openai.errors.OpenAIIoException;
import com.openai.errors.OpenAIRetryableException;
import com.openai.helpers.ChatCompletionAccumulator;
import com.openai.models.chat.completions.ChatCompletion;
import com.openai.models.chat.completions.ChatCompletionChunk;
import com.openai.models.chat.completions.ChatCompletionCreateParams;
import com.openai.models.embeddings.CreateEmbeddingResponse;
import com.openai.models.embeddings.EmbeddingCreateParams;
import com.openai.models.moderations.ModerationCreateParams;
import com.openai.models.responses.ResponseCreateParams;
import com.openai.models.responses.ResponseStreamEvent;
import io.github.yazeedx0.usagegate.BudgetExceededException;
import io.github.yazeedx0.usagegate.Guard;
import io.github.yazeedx0.usagegate.Outcome;
import io.github.yazeedx0.usagegate.ReserveOptions;
import io.github.yazeedx0.usagegate.Settled;
import io.github.yazeedx0.usagegate.UnguardedRequestException;
import io.github.yazeedx0.usagegate.testkit.FakeProvider;
import io.github.yazeedx0.usagegate.testkit.TestClient;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageReport;
import java.net.ConnectException;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/** Runs the real SDK against a local server. */
class UsageGateOpenAITest {
    private static final String CHAT = """
            {"id":"c","object":"chat.completion","created":1,"model":"gpt-4o-mini","service_tier":"default",\
            "choices":[{"index":0,"finish_reason":"stop","logprobs":null,"message":{"role":"assistant",\
            "content":"hello","refusal":null}}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}""";
    private static final String CHAT_STREAM = sse(
            chunk("[{\"index\":0,\"delta\":{\"content\":\"hel\"},\"finish_reason\":null}]", "null"),
            chunk("[{\"index\":0,\"delta\":{\"content\":\"lo\"},\"finish_reason\":\"stop\"}]", "null"),
            chunk("[]", "{\"prompt_tokens\":10,\"completion_tokens\":4,\"total_tokens\":14}"),
            "[DONE]");

    @TempDir
    Path directory;

    private TestClient client;
    private final List<Settled> settled = Collections.synchronizedList(new ArrayList<>());
    private final List<AutoCloseable> resources = new ArrayList<>();

    private static String chunk(String choices, String usage) {
        return "{\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o-mini\","
                + "\"service_tier\":\"default\",\"choices\":" + choices + ",\"usage\":" + usage + "}";
    }

    @BeforeEach
    void open() {
        client = new TestClient(directory);
    }

    @AfterEach
    void close() throws Exception {
        client.close();
        for (AutoCloseable resource : resources) {
            resource.close();
        }
    }

    private FakeProvider provider(FakeProvider.Handler handler) {
        FakeProvider provider = new FakeProvider(handler);
        resources.add(provider);
        return provider;
    }

    private Guard guard(FakeProvider provider) {
        return client.usageGate.guard().withHost(provider.host(), Usage.OPENAI).withOnSettled(settled::add);
    }

    private OpenAIClient original(FakeProvider provider) {
        OpenAIClient original = OpenAIOkHttpClient.builder()
                .apiKey("k")
                .baseUrl(provider.url() + "/v1")
                .build();
        resources.add(original::close);
        return original;
    }

    private OpenAIClient guarded(FakeProvider provider) {
        return UsageGateOpenAI.wrap(original(provider), guard(provider));
    }

    private OpenAIClientAsync guardedAsync(FakeProvider provider) {
        OpenAIClientAsync original = OpenAIOkHttpClientAsync.builder()
                .apiKey("k")
                .baseUrl(provider.url() + "/v1")
                .build();
        resources.add(original::close);
        return UsageGateOpenAI.wrap(original, guard(provider));
    }

    private static ChatCompletionCreateParams chat() {
        return ChatCompletionCreateParams.builder()
                .model("gpt-4o-mini")
                .maxCompletionTokens(5)
                .addUserMessage("hi")
                .build();
    }

    private static String content(ChatCompletion completion) {
        return completion
                .choices()
                .orElseThrow()
                .get(0)
                .message()
                .orElseThrow()
                .content()
                .orElseThrow();
    }

    /** The Responses API has other names for the counters than the older ones. */
    private void expectReport(long input, long output) {
        assertEquals(1, settled.size());
        assertEquals(Outcome.REPORTED, settled.get(0).outcome());
        UsageReport usage = settled.get(0).usage();
        assertNotNull(usage);
        assertEquals(0, usage.unreadable());
        Map<String, @Nullable Object> counters = usage.counters();
        assertNotNull(counters);
        boolean responses = usage.api().equals(Usage.RESPONSES);
        assertEquals(input, counters.get(responses ? "input_tokens" : "prompt_tokens"));
        assertEquals(output, counters.getOrDefault(responses ? "output_tokens" : "completion_tokens", 0L));
    }

    @Test
    void chatCompletionIsRepeatedByTheGuard() {
        FakeProvider provider = provider((request, out) -> {
            if (request.number() == 1) {
                json(out, 500, "{\"error\":{\"type\":\"server_error\",\"message\":\"x\"}}", "Retry-After-Ms: 1");
            } else {
                json(out, 200, CHAT);
            }
        });
        assertEquals("hello", content(guarded(provider).chat().completions().create(chat())));
        assertEquals(
                List.of("0", "1"),
                provider.requests().stream()
                        .map(request -> request.headers().get("X-Stainless-Retry-Count"))
                        .toList());
        assertEquals("Bearer k", provider.requests().get(0).headers().get("Authorization"));
        assertEquals("application/json", provider.requests().get(1).headers().get("Content-Type"));
        expectReport(10, 4);
        client.expectFacts(
                "attempt_intent", "attempt_finished", "attempt_intent", "attempt_finished", "reservation_settled");
    }

    @Test
    void chatStream() {
        FakeProvider provider = provider((request, out) -> stream(out, CHAT_STREAM, false));
        ChatCompletionAccumulator accumulator = ChatCompletionAccumulator.create();
        try (StreamResponse<ChatCompletionChunk> chunks =
                guarded(provider).chat().completions().createStreaming(chat())) {
            chunks.stream().forEach(accumulator::accumulate);
        }
        assertEquals("hello", content(accumulator.chatCompletion()));
        assertTrue(provider.requests().get(0).body().contains("\"include_usage\":true"));
        expectReport(10, 4);
    }

    @Test
    void responsesStreamAndEmbeddings() {
        FakeProvider provider = provider((request, out) -> {
            if (request.path().endsWith("/embeddings")) {
                json(
                        out,
                        200,
                        "{\"object\":\"list\",\"model\":\"text-embedding-3-small\",\"data\":[{\"object\":\"embedding\",\"index\":0,\"embedding\":[0.5]}],\"usage\":{\"prompt_tokens\":2,\"total_tokens\":2}}");
            } else {
                stream(
                        out,
                        "event: response.output_text.delta\n"
                                + sse(
                                        "{\"type\":\"response.output_text.delta\",\"sequence_number\":1,\"delta\":\"hello\"}")
                                + "event: response.completed\n"
                                + sse(
                                        "{\"type\":\"response.completed\",\"sequence_number\":2,\"response\":{\"id\":\"r\",\"status\":\"completed\",\"model\":\"gpt-4o-mini\",\"service_tier\":\"default\",\"output\":[],\"usage\":{\"input_tokens\":9,\"output_tokens\":4,\"total_tokens\":13}}}"),
                        false);
            }
        });
        OpenAIClient guarded = guarded(provider);
        try (StreamResponse<ResponseStreamEvent> events = guarded.responses()
                .createStreaming(ResponseCreateParams.builder()
                        .model("gpt-4o-mini")
                        .maxOutputTokens(16)
                        .input("hi")
                        .build())) {
            assertEquals(2, events.stream().count());
        }
        expectReport(9, 4);

        settled.clear();
        CreateEmbeddingResponse embeddings = guarded.embeddings()
                .create(EmbeddingCreateParams.builder()
                        .model("text-embedding-3-small")
                        .input("hi")
                        .build());
        assertEquals(
                0.5f,
                embeddings.data().orElseThrow().get(0).embedding().orElseThrow().get(0));
        expectReport(2, 0);
    }

    @Test
    void errorsKeepTheirTypes() {
        FakeProvider provider = provider((request, out) ->
                json(out, 400, "{\"error\":{\"type\":\"invalid_request_error\",\"code\":\"bad\",\"message\":\"no\"}}"));
        OpenAIClient guarded = guarded(provider);
        BadRequestException refused = assertThrows(
                BadRequestException.class, () -> guarded.chat().completions().create(chat()));
        assertEquals("bad", refused.code().orElseThrow());
        client.server.deny(true);
        assertThrows(
                BudgetExceededException.class,
                () -> guarded.chat().completions().create(chat()));
        assertEquals(1, provider.requests().size());
        assertThrows(
                UnguardedRequestException.class,
                () -> guarded.moderations()
                        .create(ModerationCreateParams.builder().input("x").build()));
        provider.close();
        client.server.deny(false);
        assertThrows(
                OpenAIIoException.class,
                () -> UsageGateOpenAI.wrap(original(provider), guard(provider).withMaxRetries(0))
                        .chat()
                        .completions()
                        .create(chat()));
        client.flush();
        assertEquals(List.of("uncertain", "not_dispatched"), client.server.field("attempt_finished", "outcome"));
    }

    @Test
    void asyncCallsAndStreams() throws Exception {
        FakeProvider provider = provider((request, out) -> {
            if (request.body().contains("\"stream\":true")) {
                stream(out, CHAT_STREAM, false);
            } else {
                json(out, 200, CHAT);
            }
        });
        OpenAIClientAsync guarded = guardedAsync(provider);
        assertEquals(
                "hello", content(guarded.chat().completions().create(chat()).get(10, TimeUnit.SECONDS)));
        expectReport(10, 4);
        settled.clear();
        ChatCompletionAccumulator accumulator = ChatCompletionAccumulator.create();
        // The stream closes itself when it ends; the SDK does not make it an AutoCloseable.
        AsyncStreamResponse<ChatCompletionChunk> chunks =
                guarded.chat().completions().createStreaming(chat());
        chunks.subscribe(accumulator::accumulate).onCompleteFuture().get(10, TimeUnit.SECONDS);
        assertEquals("hello", content(accumulator.chatCompletion()));
        expectReport(10, 4);

        client.server.deny(true);
        ExecutionException denied = assertThrows(
                ExecutionException.class,
                () -> guarded.chat().completions().create(chat()).get(10, TimeUnit.SECONDS));
        assertInstanceOf(BudgetExceededException.class, denied.getCause());
    }

    /** Never answers. */
    private static final class SilentTransport implements HttpClient {
        private final CompletableFuture<HttpResponse> response = new CompletableFuture<>();

        @Override
        public HttpResponse execute(HttpRequest request, RequestOptions options) {
            throw new UnsupportedOperationException();
        }

        @Override
        public CompletableFuture<HttpResponse> executeAsync(HttpRequest request, RequestOptions options) {
            return response;
        }

        @Override
        public void close() {}
    }

    /**
     * The SDK does not pass the cancellation of its future on to the transport, with or without a
     * guard. The provider goes on and bills the call, so its usage must still be settled.
     */
    @Test
    void aCancelledAsyncCallIsStillSettled() throws Exception {
        SilentTransport silent = new SilentTransport();
        CompletableFuture<ChatCompletion> unguarded = OpenAIOkHttpClientAsync.builder()
                .apiKey("k")
                .build()
                .withOptions(options -> options.httpClient(silent))
                .chat()
                .completions()
                .create(chat());
        unguarded.cancel(true);
        assertFalse(silent.response.isCancelled(), "the SDK now cancels its transport; update this test and the docs");

        CountDownLatch arrived = new CountDownLatch(1);
        CountDownLatch finish = new CountDownLatch(1);
        FakeProvider provider = provider((request, out) -> {
            arrived.countDown();
            finish.await();
            json(out, 200, CHAT);
        });
        CompletableFuture<ChatCompletion> call =
                guardedAsync(provider).chat().completions().create(chat());
        assertTrue(arrived.await(10, TimeUnit.SECONDS));
        call.cancel(true);
        finish.countDown();
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (client.server.facts("reservation_settled").isEmpty() && System.nanoTime() < deadline) {
            Thread.sleep(10);
        }
        expectReport(10, 4);
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
    }

    @Test
    void aClientForEachCustomerSharesTheTransport() {
        FakeProvider provider = provider((request, out) -> json(out, 200, CHAT));
        OpenAIClient original = original(provider);
        for (String customer : List.of("cust-A", "cust-B")) {
            OpenAIClient guarded =
                    UsageGateOpenAI.wrap(original, guard(provider).withOptions(ReserveOptions.customer(customer)));
            guarded.chat().completions().create(chat());
            guarded.close();
        }
        assertEquals("cust-A", client.server.admission(0).get("customer"));
        assertEquals("cust-B", client.server.admission(1).get("customer"));
        // The transport must survive the guarded clients.
        assertEquals("hello", content(original.chat().completions().create(chat())));
        assertEquals(2, settled.size());
    }

    @Test
    void doubleGuardingIsRefusedWithoutACharge() {
        FakeProvider provider = provider((request, out) -> json(out, 200, CHAT));
        OpenAIClient twice = UsageGateOpenAI.wrap(guarded(provider), guard(provider));
        assertThrows(
                UnguardedRequestException.class,
                () -> twice.chat().completions().create(chat()));
        assertEquals(0, provider.requests().size());
        client.flush();
        assertEquals(List.of("not_dispatched"), client.server.field("attempt_finished", "outcome"));
    }

    @Test
    void webSocketsAreRefused() {
        FakeProvider provider = provider((request, out) -> {});
        assertThrows(
                UnsupportedOperationException.class,
                () -> guarded(provider).responses().connect());
        assertEquals(0, provider.requests().size());
    }

    /** Fails like the SDK's workload identity client does when the provider refuses its token. */
    private static final class ExpiredToken implements HttpClient {
        private final AtomicInteger calls = new AtomicInteger();
        private final int failures;

        ExpiredToken(int failures) {
            this.failures = failures;
        }

        @Override
        public HttpResponse execute(HttpRequest request, RequestOptions options) {
            if (calls.incrementAndGet() <= failures) {
                throw new OpenAIRetryableException("OAuth token is expired");
            }
            throw new OpenAIIoException("Request failed", new ConnectException());
        }

        @Override
        public CompletableFuture<HttpResponse> executeAsync(HttpRequest request, RequestOptions options) {
            return CompletableFuture.failedFuture(new UnsupportedOperationException());
        }

        @Override
        public void close() {}
    }

    @Test
    void anExpiredTokenIsRepeatedAndKeepsItsType() {
        FakeProvider provider = provider((request, out) -> {});
        ExpiredToken transport = new ExpiredToken(2);
        OpenAIClient guarded = UsageGateOpenAI.wrap(
                original(provider).withOptions(options -> options.httpClient(transport)),
                guard(provider).withMaxRetries(1));
        assertThrows(
                OpenAIRetryableException.class,
                () -> guarded.chat().completions().create(chat()));
        assertEquals(2, transport.calls.get());
        client.flush();
        assertEquals(List.of("uncertain", "uncertain"), client.server.field("attempt_finished", "outcome"));
    }
}
