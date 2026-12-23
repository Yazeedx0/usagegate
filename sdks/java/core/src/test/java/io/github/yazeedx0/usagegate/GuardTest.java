package io.github.yazeedx0.usagegate;

import static io.github.yazeedx0.usagegate.testkit.FakeProvider.json;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.sse;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.stream;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.write;
import static io.github.yazeedx0.usagegate.testkit.TestClient.chatBound;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.testkit.FakeProvider;
import io.github.yazeedx0.usagegate.testkit.MeterServer;
import io.github.yazeedx0.usagegate.testkit.TestClient;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageReport;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpHeaders;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.stream.Stream;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

class GuardTest {
    private static final String CHAT = "/v1/chat/completions";
    private static final String MESSAGES = "/v1/messages";
    private static final String CHAT_REQUEST =
            "{\"model\":\"gpt-4o-mini\",\"max_completion_tokens\":5,\"messages\":[{\"role\":\"user\",\"content\":\"a<b é\"}]}";
    private static final String CHAT_STREAM_REQUEST = CHAT_REQUEST.replace("{\"model\"", "{\"stream\":true,\"model\"");
    private static final String CHAT_RESPONSE = """
            {"id":"c","model":"gpt-4o-mini-2024-07-18","service_tier":"default","choices":[{"finish_reason":"stop"}],\
            "usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14,"prompt_tokens_details":\
            {"cached_tokens":3},"completion_tokens_details":{"reasoning_tokens":1}}}""";
    private static final String MESSAGES_REQUEST =
            "{\"model\":\"claude-3-5-haiku-latest\",\"max_tokens\":5,\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}";
    private static final String MESSAGES_RESPONSE = """
            {"id":"m","type":"message","model":"claude-3-5-haiku-20241022","stop_reason":"end_turn","usage":\
            {"input_tokens":20,"cache_read_input_tokens":10,"cache_creation_input_tokens":0,"output_tokens":7,\
            "service_tier":"standard"}}""";
    private static final String[] CHAT_CHUNKS = {
        "{\"model\":\"gpt-4o-mini\",\"service_tier\":\"default\",\"choices\":[{\"delta\":{\"content\":\"hi\"}}],\"usage\":null}",
        "{\"model\":\"gpt-4o-mini\",\"service_tier\":\"default\",\"choices\":[{\"finish_reason\":\"stop\"}],\"usage\":null}",
        "{\"model\":\"gpt-4o-mini\",\"service_tier\":\"default\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"total_tokens\":14}}",
        "[DONE]"
    };
    private static final String[] MESSAGE_EVENTS = {
        "{\"type\":\"message_start\",\"message\":{\"model\":\"claude-3-5-haiku-20241022\",\"usage\":{\"input_tokens\":20,\"cache_read_input_tokens\":10,\"cache_creation_input_tokens\":0,\"output_tokens\":1,\"service_tier\":\"standard\"}}}",
        "{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}",
        "{\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":7}}",
        "{\"type\":\"message_stop\"}"
    };

    @TempDir
    Path directory;

    private TestClient client;
    private final List<Settled> settled = Collections.synchronizedList(new ArrayList<>());
    private final List<AutoCloseable> resources = new ArrayList<>();
    private final HttpClient http =
            HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();
    private final Guard.Transport transport = new JdkTransport(http, Duration.ofSeconds(10));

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

    private Guard guard(FakeProvider provider, String name) {
        return client.usageGate.guard().withHost(provider.host(), name).withOnSettled(settled::add);
    }

    private static ProviderRequest request(FakeProvider provider, String path, String body, String... headers) {
        Map<String, List<String>> fields = new HashMap<>(Map.of("Content-Type", List.of("application/json")));
        for (int i = 0; i < headers.length; i += 2) {
            fields.put(headers[i], List.of(headers[i + 1]));
        }
        return new ProviderRequest(
                "POST",
                URI.create(provider.url() + path),
                HttpHeaders.of(fields, (name, value) -> true),
                body.getBytes(StandardCharsets.UTF_8));
    }

    private static String text(ProviderResponse response) throws IOException {
        try (response) {
            return new String(response.body().readAllBytes(), StandardCharsets.UTF_8);
        }
    }

    /** Returns the usage report of the first finished attempt. */
    private Map<String, @Nullable Object> report() {
        Map<String, @Nullable Object> report =
                Json.object(client.server.facts("attempt_finished").get(0).get("report"));
        assertNotNull(report);
        return report;
    }

    static Stream<Arguments> apis() {
        return Stream.of(
                Arguments.of(Usage.OPENAI, CHAT, CHAT_REQUEST, CHAT_RESPONSE),
                Arguments.of(
                        Usage.OPENAI,
                        "/v1/responses",
                        "{\"model\":\"gpt-4o-mini\",\"max_output_tokens\":5,\"input\":\"hi\"}",
                        "{\"id\":\"r\",\"status\":\"completed\",\"model\":\"gpt-4o-mini\",\"output\":[],\"usage\":{\"input_tokens\":9,\"input_tokens_details\":{\"cached_tokens\":2},\"output_tokens\":4,\"output_tokens_details\":{\"reasoning_tokens\":0},\"total_tokens\":13}}"),
                Arguments.of(
                        Usage.OPENAI,
                        "/v1/embeddings",
                        "{\"model\":\"text-embedding-3-small\",\"input\":\"hello\"}",
                        "{\"object\":\"list\",\"model\":\"text-embedding-3-small\",\"data\":[],\"usage\":{\"prompt_tokens\":2,\"total_tokens\":2}}"),
                Arguments.of(Usage.ANTHROPIC, MESSAGES, MESSAGES_REQUEST, MESSAGES_RESPONSE));
    }

    @ParameterizedTest
    @MethodSource("apis")
    void everyApiIsMetered(String name, String path, String body, String answer) throws Exception {
        List<Integer> intents = Collections.synchronizedList(new ArrayList<>());
        FakeProvider provider = provider((request, out) -> {
            client.flush();
            intents.add(client.server.facts("attempt_intent").size());
            json(out, 200, answer);
        });
        Guard guard = guard(provider, name).withOptions(ReserveOptions.tags(Map.of("team", "a")));
        assertTrue(guard.covers("POST", URI.create(provider.url() + path)));
        assertEquals(answer, text(guard.send(request(provider, path, body), transport)));

        assertEquals(body, provider.requests().get(0).body());
        assertEquals(List.of(1), intents, "the intent was not durable before the call");
        assertEquals(1, settled.size());
        assertEquals(Outcome.REPORTED, settled.get(0).outcome());
        UsageReport usage = settled.get(0).usage();
        assertNotNull(usage);
        String counters = Json.canonical(Json.parseObject(answer).get("usage"));
        assertEquals(counters, Json.canonical(usage.counters()));
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        assertEquals(counters, Json.canonical(report().get("usage")));
        assertEquals(
                MeterServer.BOUND_NANO,
                client.server.held(client.server
                        .field("attempt_finished", "reservation_id")
                        .get(0)));
        assertEquals(List.of("req_42"), client.server.field("attempt_finished", "provider_request_id"));
    }

    @Test
    void theGuardOwnsRetries() throws Exception {
        FakeProvider provider = provider((request, out) -> {
            if (request.number() < 3) {
                json(
                        out,
                        429,
                        "{\"error\":{\"type\":\"rate_limit_exceeded\",\"message\":\"secret prompt text\"}}",
                        "Retry-After-Ms: 1");
            } else {
                json(out, 200, CHAT_RESPONSE);
            }
        });
        ProviderResponse response = guard(provider, Usage.OPENAI)
                .send(request(provider, CHAT, CHAT_REQUEST, "x-stainless-retry-count", "0"), transport);
        assertEquals(CHAT_RESPONSE, text(response));
        assertEquals(
                List.of("0", "1", "2"),
                provider.requests().stream()
                        .map(request -> request.headers().get("X-Stainless-Retry-Count"))
                        .toList());
        assertTrue(
                provider.requests().stream().allMatch(request -> request.body().equals(CHAT_REQUEST)));
        client.flush();
        assertEquals(3, client.server.facts("attempt_intent").size());
        assertEquals(List.of("uncertain", "uncertain", "reported"), client.server.field("attempt_finished", "outcome"));
        assertEquals(
                "rate_limit_exceeded",
                client.server.field("attempt_finished", "error_class").get(0));
        String facts = Json.canonical(client.server.facts());
        assertFalse(facts.contains("secret") || facts.contains("a<b"), "a fact contains message content");
    }

    @Test
    void theLastErrorIsReturnedUnchanged() throws Exception {
        String body = "{\"error\":{\"message\":\"boom\"}}";
        FakeProvider provider = provider((request, out) -> json(out, 500, body));
        ProviderResponse response =
                guard(provider, Usage.OPENAI).withMaxRetries(0).send(request(provider, CHAT, CHAT_REQUEST), transport);
        assertEquals(500, response.status());
        assertEquals(body, text(response));
        assertEquals(1, provider.requests().size());
        client.flush();
        assertEquals(List.of("http_500"), client.server.field("attempt_finished", "error_class"));
    }

    @Test
    void redirectsAreNotFollowed() throws Exception {
        FakeProvider provider = provider((request, out) -> json(out, 307, "{}", "Location: " + CHAT));
        ProviderResponse response =
                guard(provider, Usage.OPENAI).send(request(provider, CHAT, CHAT_REQUEST), transport);
        assertEquals(307, response.status());
        assertEquals(1, provider.requests().size());
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        HttpClient following = HttpClient.newBuilder()
                .followRedirects(HttpClient.Redirect.NORMAL)
                .build();
        assertThrows(IllegalArgumentException.class, () -> new JdkTransport(following, Duration.ofSeconds(1)));
    }

    @Test
    void unreachableProviderIsNotDispatched() {
        FakeProvider provider = provider((request, out) -> {});
        provider.close();
        assertThrows(
                IOException.class,
                () -> guard(provider, Usage.OPENAI)
                        .withMaxRetries(1)
                        .send(request(provider, CHAT, CHAT_REQUEST), transport));
        client.flush();
        assertEquals(List.of("not_dispatched", "not_dispatched"), client.server.field("attempt_finished", "outcome"));
        assertEquals(1, client.server.calls().size(), "an unsent attempt was topped up");
    }

    @Test
    void deniedCallsNeverReachTheProvider() {
        client.server.deny(true);
        FakeProvider provider = provider((request, out) -> {});
        assertThrows(
                BudgetExceededException.class,
                () -> guard(provider, Usage.OPENAI).send(request(provider, CHAT, CHAT_REQUEST), transport));
        assertEquals(0, provider.requests().size());
    }

    @Test
    void whatCannotBeMeteredIsRefused() {
        FakeProvider provider = provider((request, out) -> {});
        Guard guard = guard(provider, Usage.OPENAI)
                .withUnmetered((method, uri) -> uri.getPath().endsWith("/files"));
        URI base = URI.create(provider.url());
        assertThrows(UnguardedRequestException.class, () -> guard.covers("POST", base.resolve("/v1/batches")));
        assertThrows(
                UnguardedRequestException.class, () -> guard.covers("POST", URI.create("http://other.example" + CHAT)));
        assertFalse(guard.covers("POST", base.resolve("/v1/files")));
        assertFalse(guard.covers("GET", base.resolve("/v1/models")));
        assertThrows(UnguardedRequestException.class, () -> guard.send(request(provider, CHAT, "hello"), transport));
        assertThrows(
                UnguardedRequestException.class,
                () -> guard.send(request(provider, CHAT, CHAT_REQUEST, "Content-Encoding", "gzip"), transport));
        assertThrows(
                UnboundedRequestException.class,
                () -> guard.send(request(provider, CHAT, "{\"model\":\"gpt-4o-mini\",\"messages\":7}"), transport));
        assertThrows(IllegalArgumentException.class, () -> guard.withHost("x", Usage.GOOGLE));
        assertEquals(0, provider.requests().size());
        assertEquals(List.of(), client.server.calls());
    }

    @Test
    void explicitBoundCoversUnboundableRequests() throws Exception {
        FakeProvider provider = provider((request, out) -> json(out, 200, CHAT_RESPONSE));
        Guard guard = guard(provider, Usage.OPENAI);
        String image =
                "{\"model\":\"gpt-4o-mini\",\"service_tier\":\"flex\",\"messages\":[{\"role\":\"user\",\"content\":[{\"type\":\"image_url\",\"image_url\":{\"url\":\"x\"}}]}]}";
        guard.withBound(chatBound(777)).send(request(provider, CHAT, image), transport);
        client.flush();
        assertEquals(777, MeterServer.number(client.server.admission(0).get("bound_nano")));
        assertEquals(Map.of("service_tier", "flex"), Json.object(report().get("requested")));

        Bound other = Bound.manual(1, Usage.OPENAI, Usage.CHAT_COMPLETIONS, "gpt-4o");
        assertThrows(
                IllegalArgumentException.class,
                () -> guard.withBound(other).send(request(provider, CHAT, CHAT_REQUEST), transport));
        assertThrows(
                UnboundedRequestException.class,
                () -> guard.withBound(chatBound(777))
                        .withStrict()
                        .send(request(provider, CHAT, CHAT_REQUEST), transport));
        assertEquals(1, provider.requests().size());
    }

    private static FakeProvider.Handler cutOnce(String complete) {
        return (request, out) -> {
            if (request.number() == 1) {
                write(out, "HTTP/1.1 200 OK\r\nContent-Length: 1000\r\nConnection: close\r\n\r\n{\"id\":");
            } else {
                json(out, 200, complete);
            }
        };
    }

    @Test
    void openAiDoesNotRepeatABrokenAnswer() throws Exception {
        FakeProvider provider = provider(cutOnce(CHAT_RESPONSE));
        ProviderResponse response =
                guard(provider, Usage.OPENAI).send(request(provider, CHAT, CHAT_REQUEST), transport);
        assertEquals("{\"id\":", new String(response.body().readNBytes(6), StandardCharsets.UTF_8));
        assertThrows(IOException.class, () -> response.body().read());
        assertEquals(1, provider.requests().size());
        client.flush();
        assertEquals(List.of("uncertain"), client.server.field("attempt_finished", "outcome"));
        assertEquals(List.of("null"), client.server.field("attempt_finished", "report"));
    }

    @Test
    void anthropicRepeatsABrokenAnswer() throws Exception {
        FakeProvider provider = provider(cutOnce(MESSAGES_RESPONSE));
        ProviderResponse response =
                guard(provider, Usage.ANTHROPIC).send(request(provider, MESSAGES, MESSAGES_REQUEST), transport);
        assertEquals(MESSAGES_RESPONSE, text(response));
        client.flush();
        assertEquals(List.of("uncertain", "reported"), client.server.field("attempt_finished", "outcome"));
    }

    @Test
    void unreadableUsageIsReportedAndNeverZero() throws Exception {
        FakeProvider provider = provider(
                (request, out) -> json(out, 200, request.number() == 1 ? "[]" : CHAT_RESPONSE, "Content-Encoding: br"));
        Guard guard = guard(provider, Usage.OPENAI);
        guard.send(request(provider, CHAT, CHAT_REQUEST), transport).close();
        guard.send(request(provider, CHAT, CHAT_REQUEST), transport).close();
        assertEquals(2, client.reported.size());
        client.flush();
        assertEquals(List.of("reported", "reported"), client.server.field("attempt_finished", "outcome"));
        assertNull(report().get("usage"));
        assertEquals(1, MeterServer.number(report().get("unreadable")));
    }

    @Test
    void aBrokenListenerDoesNotLoseTheAnswer() throws Exception {
        FakeProvider provider = provider((request, out) -> json(out, 200, CHAT_RESPONSE));
        ProviderResponse response = guard(provider, Usage.OPENAI)
                .withOnSettled(result -> {
                    throw new IllegalStateException("listener");
                })
                .send(request(provider, CHAT, CHAT_REQUEST), transport);
        assertEquals(CHAT_RESPONSE, text(response));
        assertEquals(1, client.reported.size());
    }

    @Test
    void cancelledAsyncCallIsUncertain() throws Exception {
        CountDownLatch arrived = new CountDownLatch(1);
        CountDownLatch finish = new CountDownLatch(1);
        FakeProvider provider = provider((request, out) -> {
            arrived.countDown();
            finish.await();
        });
        Guard guard = guard(provider, Usage.OPENAI);
        CompletableFuture<ProviderResponse> call =
                guard.async(() -> guard.send(request(provider, CHAT, CHAT_REQUEST), transport));
        assertTrue(arrived.await(10, TimeUnit.SECONDS));
        assertTrue(call.cancel(true));
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (client.server.facts("reservation_settled").isEmpty() && System.nanoTime() < deadline) {
            Thread.sleep(10);
        }
        finish.countDown();
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        assertEquals(List.of("uncertain"), client.server.field("attempt_finished", "outcome"));
        assertEquals(List.of("canceled"), client.server.field("attempt_finished", "error_class"));
    }

    @Test
    void asyncCallsReturnTheAnswerOrTheError() throws Exception {
        FakeProvider provider = provider((request, out) -> json(out, 200, CHAT_RESPONSE));
        Guard guard = guard(provider, Usage.OPENAI);
        assertEquals(
                CHAT_RESPONSE,
                text(guard.async(() -> guard.send(request(provider, CHAT, CHAT_REQUEST), transport))
                        .get(10, TimeUnit.SECONDS)));
        client.server.deny(true);
        Throwable denied = assertThrows(
                        ExecutionException.class,
                        () -> guard.async(() -> guard.send(request(provider, CHAT, CHAT_REQUEST), transport))
                                .get(10, TimeUnit.SECONDS))
                .getCause();
        assertTrue(denied instanceof BudgetExceededException);
    }

    static Stream<Arguments> streams() {
        String chat = sse(CHAT_CHUNKS);
        String messages = sse(MESSAGE_EVENTS);
        String start = sse(MESSAGE_EVENTS[0]);
        String chatError = sse(CHAT_CHUNKS[0], "{\"error\":{\"message\":\"overloaded\"}}");
        String messagesError = sse(
                MESSAGE_EVENTS[0], MESSAGE_EVENTS[1], "{\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\"}}");
        // name, request, events, cut off, bytes read before closing (0: all), output tokens (null: no
        // usage), and whether it was interrupted, errored, ended and has totals
        return Stream.of(
                streamed("chat", chat, false, 0, 4L, false, false, true, true),
                streamed("chat closed at the end", chat, false, chat.length(), 4L, true, false, true, true),
                streamed(
                        "chat without usage",
                        sse(CHAT_CHUNKS[0], CHAT_CHUNKS[1]),
                        false,
                        0,
                        null,
                        false,
                        false,
                        true,
                        false),
                streamed("chat cut", sse(CHAT_CHUNKS[0]), true, 0, null, true, false, false, false),
                streamed("chat closed early", chat, false, 20, null, true, false, false, false),
                streamed("chat with an error", chatError, false, 0, null, false, true, false, false),
                streamed("messages", messages, false, 0, 7L, false, false, true, true),
                streamed("messages with CRLF", messages.replace("\n", "\r\n"), false, 0, 7L, false, false, true, true),
                streamed(
                        "messages cut",
                        sse(MESSAGE_EVENTS[0], MESSAGE_EVENTS[1]),
                        true,
                        0,
                        1L,
                        true,
                        false,
                        false,
                        false),
                streamed(
                        "messages without a stop",
                        sse(MESSAGE_EVENTS[0], MESSAGE_EVENTS[1], MESSAGE_EVENTS[2]),
                        false,
                        0,
                        7L,
                        false,
                        false,
                        false,
                        true),
                streamed("messages closed early", messages, false, start.length(), 1L, true, false, false, false),
                streamed("messages with an error", messagesError, false, 0, 1L, false, true, false, false));
    }

    private static Arguments streamed(
            String name,
            String events,
            boolean cut,
            int readUntil,
            @Nullable Long output,
            boolean interrupted,
            boolean errored,
            boolean ended,
            boolean totals) {
        return Arguments.of(
                name,
                name.startsWith("chat") ? CHAT_STREAM_REQUEST : MESSAGES_REQUEST,
                events,
                cut,
                readUntil,
                output,
                new UsageReport.StreamEnd(interrupted, errored, ended, totals));
    }

    @ParameterizedTest(name = "{0}")
    @MethodSource("streams")
    void streamsAreSettledOnce(
            String name,
            String body,
            String events,
            boolean cut,
            int readUntil,
            @Nullable Long output,
            UsageReport.StreamEnd end)
            throws Exception {
        boolean chat = name.startsWith("chat");
        FakeProvider provider = provider((request, out) -> stream(out, events, cut));
        ProviderResponse response = guard(provider, chat ? Usage.OPENAI : Usage.ANTHROPIC)
                .send(request(provider, chat ? CHAT : MESSAGES, body), transport);
        String sent = provider.requests().get(0).body();
        assertEquals(chat, sent.contains("\"stream_options\":{\"include_usage\":true}"), sent);
        assertEquals(chat, sent.contains("a<b é"), "the message text was changed");

        InputStream content = response.body();
        if (readUntil > 0) {
            String read = new String(content.readNBytes(readUntil), StandardCharsets.UTF_8);
            assertEquals(events.substring(0, readUntil), read);
        } else if (cut) {
            assertThrows(IOException.class, content::readAllBytes);
        } else {
            assertEquals(events, new String(content.readAllBytes(), StandardCharsets.UTF_8));
        }
        response.close();
        response.close();
        assertEquals(1, settled.size());
        UsageReport usage = settled.get(0).usage();
        assertNotNull(usage);
        assertEquals(end, usage.stream());
        assertEquals(0, usage.unreadable());
        Map<String, @Nullable Object> counters = usage.counters();
        assertEquals(output, counters == null ? null : counters.get(chat ? "completion_tokens" : "output_tokens"));
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        assertEquals(List.of("reported"), client.server.field("attempt_finished", "outcome"));
        assertEquals(Json.canonical(counters), Json.canonical(report().get("usage")));
    }

    @Test
    void streamsAreNotBuffered() throws Exception {
        CountDownLatch proceed = new CountDownLatch(1);
        String first = sse(CHAT_CHUNKS[0]);
        FakeProvider provider = provider((request, out) -> {
            stream(out, first, false);
            proceed.await();
            write(out, sse(CHAT_CHUNKS[1], CHAT_CHUNKS[2]));
        });
        try (ProviderResponse response =
                guard(provider, Usage.OPENAI).send(request(provider, CHAT, CHAT_STREAM_REQUEST), transport)) {
            assertEquals(first, new String(response.body().readNBytes(first.length()), StandardCharsets.UTF_8));
            proceed.countDown(); // reached only because the first event arrived while the stream was open
            response.body().readAllBytes();
        }
        UsageReport usage = settled.get(0).usage();
        assertEquals(new UsageReport.StreamEnd(false, false, true, true), usage == null ? null : usage.stream());
    }

    @Test
    void aStreamCanBeClosedWhileAnotherThreadReads() throws Exception {
        CountDownLatch finish = new CountDownLatch(1);
        FakeProvider provider = provider((request, out) -> {
            stream(out, sse(CHAT_CHUNKS[0]), false);
            finish.await();
        });
        ProviderResponse response =
                guard(provider, Usage.OPENAI).send(request(provider, CHAT, CHAT_STREAM_REQUEST), transport);
        response.body().readNBytes(sse(CHAT_CHUNKS[0]).length());
        Thread reader = new Thread(() -> {
            try {
                response.body().readAllBytes();
            } catch (IOException closed) {
                // Expected: the stream was closed.
            }
        });
        reader.start();
        response.close();
        reader.join(TimeUnit.SECONDS.toMillis(10));
        finish.countDown();
        assertFalse(reader.isAlive());
        assertEquals(1, settled.size());
        UsageReport usage = settled.get(0).usage();
        assertEquals(new UsageReport.StreamEnd(true, false, false, false), usage == null ? null : usage.stream());
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
    }

    @Test
    void anExplicitIncludeUsageIsKept() throws Exception {
        Map<String, String> cases = Map.of(
                "{\"include_usage\":false}", "{\"include_usage\":false}",
                "{\"x\":1}", "{\"x\":1,\"include_usage\":true}",
                "null", "{\"include_usage\":true}");
        for (Map.Entry<String, String> options : cases.entrySet()) {
            FakeProvider provider = provider((request, out) -> stream(out, sse(CHAT_CHUNKS), false));
            String body = CHAT_STREAM_REQUEST.replace(
                    "{\"stream\"", "{\"stream_options\":" + options.getKey() + ",\"stream\"");
            text(guard(provider, Usage.OPENAI).send(request(provider, CHAT, body), transport));
            String sent = provider.requests().get(0).body();
            assertTrue(sent.contains("\"stream_options\":" + options.getValue()), sent);
        }
    }

    @Test
    void anInnerGuardRefusesTheAttemptWithoutACharge() {
        // Provider modules mark attempts, so that a client that is wrapped twice pays for one call only.
        FakeProvider provider = provider((request, out) -> {});
        assertThrows(
                UnguardedRequestException.class,
                () -> guard(provider, Usage.OPENAI).send(request(provider, CHAT, CHAT_REQUEST), request -> {
                    throw new UnguardedRequestException("already guarded");
                }));
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        assertEquals(List.of("not_dispatched"), client.server.field("attempt_finished", "outcome"));
    }
}
