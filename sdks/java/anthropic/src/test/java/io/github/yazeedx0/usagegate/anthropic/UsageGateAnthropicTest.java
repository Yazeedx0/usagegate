package io.github.yazeedx0.usagegate.anthropic;

import static io.github.yazeedx0.usagegate.testkit.FakeProvider.json;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.sse;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.stream;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.anthropic.client.AnthropicClient;
import com.anthropic.client.AnthropicClientAsync;
import com.anthropic.client.okhttp.AnthropicOkHttpClient;
import com.anthropic.client.okhttp.AnthropicOkHttpClientAsync;
import com.anthropic.core.http.AsyncStreamResponse;
import com.anthropic.core.http.StreamResponse;
import com.anthropic.errors.AnthropicIoException;
import com.anthropic.errors.BadRequestException;
import com.anthropic.helpers.MessageAccumulator;
import com.anthropic.models.messages.Message;
import com.anthropic.models.messages.MessageCountTokensParams;
import com.anthropic.models.messages.MessageCreateParams;
import com.anthropic.models.messages.RawMessageStreamEvent;
import com.anthropic.models.messages.batches.BatchCreateParams;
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
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/** Runs the real SDK against a local server. */
class UsageGateAnthropicTest {
    private static final String MODEL = "claude-3-5-haiku-latest";
    private static final String MESSAGE = """
            {"id":"m","type":"message","role":"assistant","model":"claude-3-5-haiku-20241022","content":\
            [{"type":"text","text":"hello","citations":null}],"stop_reason":"end_turn","stop_sequence":null,"usage":\
            {"input_tokens":20,"cache_read_input_tokens":0,"cache_creation_input_tokens":0,"output_tokens":7,\
            "service_tier":"standard"}}""";
    private static final String[] EVENTS = {
        "{\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-3-5-haiku-20241022\",\"content\":[],\"stop_reason\":null,\"stop_sequence\":null,\"usage\":{\"input_tokens\":20,\"cache_read_input_tokens\":0,\"cache_creation_input_tokens\":0,\"output_tokens\":1,\"service_tier\":\"standard\"}}}",
        "{\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\",\"citations\":null}}",
        "{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello\"}}",
        "{\"type\":\"content_block_stop\",\"index\":0}",
        "{\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":7}}",
        "{\"type\":\"message_stop\"}"
    };

    @TempDir
    Path directory;

    private TestClient client;
    private final List<Settled> settled = Collections.synchronizedList(new ArrayList<>());
    private final List<AutoCloseable> resources = new ArrayList<>();

    /** The SDK reads the event name, not the type in the data. */
    private static String events(int count) {
        StringBuilder text = new StringBuilder();
        for (String event : List.of(EVENTS).subList(0, count)) {
            String type = event.substring("{\"type\":\"".length(), event.indexOf('"', "{\"type\":\"".length()));
            text.append("event: ").append(type).append('\n').append(sse(event));
        }
        return text.toString();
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
        return client.usageGate
                .guard()
                .withHost(provider.host(), Usage.ANTHROPIC)
                .withOnSettled(settled::add);
    }

    private AnthropicClient original(FakeProvider provider) {
        AnthropicClient original = AnthropicOkHttpClient.builder()
                .apiKey("k")
                .baseUrl(provider.url())
                .build();
        resources.add(original::close);
        return original;
    }

    private AnthropicClient guarded(FakeProvider provider) {
        return UsageGateAnthropic.wrap(original(provider), guard(provider));
    }

    private AnthropicClientAsync guardedAsync(FakeProvider provider) {
        AnthropicClientAsync original = AnthropicOkHttpClientAsync.builder()
                .apiKey("k")
                .baseUrl(provider.url())
                .build();
        resources.add(original::close);
        return UsageGateAnthropic.wrap(original, guard(provider));
    }

    private static MessageCreateParams message() {
        return MessageCreateParams.builder()
                .model(MODEL)
                .maxTokens(5)
                .addUserMessage("hi")
                .build();
    }

    private static String content(Message message) {
        return message.content().get(0).asText().text();
    }

    private UsageReport expectReport(long output) {
        assertEquals(1, settled.size());
        assertEquals(Outcome.REPORTED, settled.get(0).outcome());
        UsageReport usage = settled.get(0).usage();
        assertNotNull(usage);
        assertEquals(0, usage.unreadable());
        Map<String, @Nullable Object> counters = usage.counters();
        assertNotNull(counters);
        assertEquals(20L, counters.get("input_tokens"));
        assertEquals(output, counters.get("output_tokens"));
        return usage;
    }

    @Test
    void messageIsRepeatedByTheGuard() {
        FakeProvider provider = provider((request, out) -> {
            if (request.number() == 1) {
                json(
                        out,
                        529,
                        "{\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"x\"}}",
                        "Retry-After-Ms: 1");
            } else {
                json(out, 200, MESSAGE);
            }
        });
        assertEquals("hello", content(guarded(provider).messages().create(message())));
        assertEquals(
                List.of("0", "1"),
                provider.requests().stream()
                        .map(request -> request.headers().get("X-Stainless-Retry-Count"))
                        .toList());
        assertEquals("Bearer k", provider.requests().get(1).headers().get("Authorization"));
        expectReport(7);
        client.expectFacts(
                "attempt_intent", "attempt_finished", "attempt_intent", "attempt_finished", "reservation_settled");
    }

    @Test
    void aBrokenAnswerIsRepeated() {
        FakeProvider provider = provider((request, out) -> {
            if (request.number() == 1) {
                FakeProvider.write(out, "HTTP/1.1 200 OK\r\nContent-Length: 1000\r\nConnection: close\r\n\r\n{\"id\":");
            } else {
                json(out, 200, MESSAGE);
            }
        });
        assertEquals("hello", content(guarded(provider).messages().create(message())));
        client.flush();
        assertEquals(List.of("uncertain", "reported"), client.server.field("attempt_finished", "outcome"));
    }

    @Test
    void messageStream() {
        FakeProvider provider = provider((request, out) -> stream(out, events(EVENTS.length), false));
        MessageAccumulator accumulator = MessageAccumulator.create();
        try (StreamResponse<RawMessageStreamEvent> events =
                guarded(provider).messages().createStreaming(message())) {
            events.stream().forEach(accumulator::accumulate);
        }
        assertEquals("hello", content(accumulator.message()));
        expectReport(7);
    }

    @Test
    void aCutStreamKeepsItsErrorAndTheReportedUsage() {
        FakeProvider provider = provider((request, out) -> stream(out, events(3), true));
        AnthropicClient guarded = guarded(provider);
        try (StreamResponse<RawMessageStreamEvent> events = guarded.messages().createStreaming(message())) {
            assertThrows(AnthropicIoException.class, () -> events.stream().forEach(event -> {}));
        }
        assertEquals(1, provider.requests().size());
        assertEquals(new UsageReport.StreamEnd(true, false, false, false), expectReport(1).stream());
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
    }

    @Test
    void errorsKeepTheirTypes() {
        FakeProvider provider = provider((request, out) -> json(
                out, 400, "{\"type\":\"error\",\"error\":{\"type\":\"invalid_request_error\",\"message\":\"no\"}}"));
        AnthropicClient guarded = guarded(provider);
        assertThrows(BadRequestException.class, () -> guarded.messages().create(message()));
        client.server.deny(true);
        assertThrows(BudgetExceededException.class, () -> guarded.messages().create(message()));
        assertEquals(1, provider.requests().size());
        assertThrows(
                UnguardedRequestException.class,
                () -> guarded.messages()
                        .batches()
                        .create(BatchCreateParams.builder().requests(List.of()).build()));
        assertEquals(1, provider.requests().size());
    }

    @Test
    void tokenCountingPassesWhenItIsDeclaredUnmetered() {
        FakeProvider provider = provider((request, out) -> json(out, 200, "{\"input_tokens\":3}"));
        AnthropicClient guarded = UsageGateAnthropic.wrap(
                original(provider),
                guard(provider).withUnmetered((method, uri) -> uri.getPath().equals("/v1/messages/count_tokens")));
        MessageCountTokensParams params = MessageCountTokensParams.builder()
                .model(MODEL)
                .addUserMessage("hi")
                .build();
        assertEquals(3, guarded.messages().countTokens(params).inputTokens());
        assertThrows(
                UnguardedRequestException.class,
                () -> guarded(provider).messages().countTokens(params));
        assertEquals(1, provider.requests().size());
        assertEquals(List.of(), client.server.calls());
    }

    @Test
    void asyncCallsAndStreams() throws Exception {
        FakeProvider provider = provider((request, out) -> {
            if (request.body().contains("\"stream\":true")) {
                stream(out, events(EVENTS.length), false);
            } else {
                json(out, 200, MESSAGE);
            }
        });
        AnthropicClientAsync guarded = guardedAsync(provider);
        assertEquals("hello", content(guarded.messages().create(message()).get(10, TimeUnit.SECONDS)));
        expectReport(7);
        settled.clear();
        MessageAccumulator accumulator = MessageAccumulator.create();
        AsyncStreamResponse<RawMessageStreamEvent> events = guarded.messages().createStreaming(message());
        events.subscribe(accumulator::accumulate).onCompleteFuture().get(10, TimeUnit.SECONDS);
        assertEquals("hello", content(accumulator.message()));
        expectReport(7);

        client.server.deny(true);
        ExecutionException denied = assertThrows(
                ExecutionException.class,
                () -> guarded.messages().create(message()).get(10, TimeUnit.SECONDS));
        assertInstanceOf(BudgetExceededException.class, denied.getCause());
    }

    @Test
    void cancelledAsyncCallIsUncertain() throws Exception {
        CountDownLatch arrived = new CountDownLatch(1);
        CountDownLatch finish = new CountDownLatch(1);
        FakeProvider provider = provider((request, out) -> {
            arrived.countDown();
            finish.await();
        });
        CompletableFuture<Message> call = guardedAsync(provider).messages().create(message());
        assertTrue(arrived.await(10, TimeUnit.SECONDS));
        call.cancel(true);
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (client.server.facts("reservation_settled").isEmpty() && System.nanoTime() < deadline) {
            Thread.sleep(10);
        }
        finish.countDown();
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        assertEquals(List.of("uncertain"), client.server.field("attempt_finished", "outcome"));
    }

    @Test
    void aClientForEachCustomerSharesTheTransport() {
        FakeProvider provider = provider((request, out) -> json(out, 200, MESSAGE));
        AnthropicClient original = original(provider);
        for (String customer : List.of("cust-A", "cust-B")) {
            UsageGateAnthropic.wrap(original, guard(provider).withOptions(ReserveOptions.customer(customer)))
                    .messages()
                    .create(message());
        }
        assertEquals("cust-A", client.server.admission(0).get("customer"));
        assertEquals("cust-B", client.server.admission(1).get("customer"));
        assertEquals("hello", content(original.messages().create(message())));
        assertEquals(2, settled.size());
    }

    @Test
    void doubleGuardingIsRefusedWithoutACharge() {
        FakeProvider provider = provider((request, out) -> json(out, 200, MESSAGE));
        AnthropicClient twice = UsageGateAnthropic.wrap(guarded(provider), guard(provider));
        assertThrows(UnguardedRequestException.class, () -> twice.messages().create(message()));
        assertEquals(0, provider.requests().size());
        client.flush();
        assertEquals(List.of("not_dispatched"), client.server.field("attempt_finished", "outcome"));
    }
}
