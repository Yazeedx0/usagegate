package io.github.yazeedx0.usagegate;

import static io.github.yazeedx0.usagegate.testkit.FakeProvider.json;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.sse;
import static io.github.yazeedx0.usagegate.testkit.FakeProvider.stream;
import static io.github.yazeedx0.usagegate.testkit.TestClient.chatBound;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.pricing.BoundQuality;
import io.github.yazeedx0.usagegate.pricing.Quote;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.testkit.FakeProvider;
import io.github.yazeedx0.usagegate.testkit.MeterServer;
import io.github.yazeedx0.usagegate.testkit.TestClient;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpHeaders;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.stream.Stream;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/** Calls whose bound and charge the server computes. */
class MeasuredCallTest {
    private static final String CHAT = "/v1/chat/completions";
    private static final String CHAT_REQUEST =
            "{\"model\":\"gpt-4o-mini\",\"max_completion_tokens\":5,\"messages\":[{\"role\":\"user\",\"content\":\"hello\"}]}";
    private static final String CHAT_RESPONSE =
            "{\"model\":\"gpt-4o-mini\",\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1}}";

    @TempDir
    Path directory;

    private TestClient client;
    private final Guard.Transport transport = new JdkTransport(HttpClient.newHttpClient(), Duration.ofSeconds(10));

    @BeforeEach
    void open() {
        client = new TestClient(directory);
    }

    @AfterEach
    void close() {
        client.close();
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

    private void send(FakeProvider provider, Guard guard) throws IOException {
        guard.withHost(provider.host(), Usage.OPENAI)
                .send(request(provider, CHAT, CHAT_REQUEST), transport)
                .close();
    }

    @Test
    void theServersBoundCoversEveryAttempt() throws Exception {
        client.server.bound(3000, "provisional");
        try (FakeProvider provider = new FakeProvider(
                (request, out) -> json(out, request.number() == 1 ? 500 : 200, CHAT_RESPONSE, "Retry-After-Ms: 1"))) {
            send(provider, client.usageGate.guard());
        }
        client.flush();
        assertEquals(
                Set.of(
                        "reservation_id",
                        "logical_call_id",
                        "tags",
                        "provider",
                        "api",
                        "model",
                        "lease_seconds",
                        "measurements"),
                client.server.admission(0).keySet());
        String reservation =
                client.server.field("attempt_intent", "reservation_id").get(0);
        assertEquals(List.of("/v1/admissions", "/v1/admissions/" + reservation + "/topups"), client.server.calls());
        assertEquals(6000, client.server.held(reservation), "the second attempt has no hold of its own");
        assertEquals(List.of("uncertain", "reported"), client.server.field("attempt_finished", "outcome"));
    }

    @Test
    void aDenialNamesTheServersBound() {
        client.server.bound(3000, "provisional");
        client.server.deny(true);
        try (FakeProvider provider = FakeProvider.answering(200, CHAT_RESPONSE)) {
            BudgetExceededException denied =
                    assertThrows(BudgetExceededException.class, () -> send(provider, client.usageGate.guard()));
            assertEquals(3000, denied.requestedNano());
            assertEquals(0, provider.requests().size());
        }
        client.expectFacts("reservation_abandoned");
    }

    @Test
    void theServerDecidesWhetherAStrictCallIsVerified() throws Exception {
        try (FakeProvider provider = FakeProvider.answering(200, CHAT_RESPONSE)) {
            Guard strict = client.usageGate.guard().withStrict();
            UnboundedRequestException refused =
                    assertThrows(UnboundedRequestException.class, () -> send(provider, strict));
            assertEquals(List.of("not verified"), refused.reasons());
            assertEquals(422, refused.status());
            assertEquals("unbounded_request", refused.code());
            assertEquals(0, provider.requests().size());
            client.expectFacts("reservation_abandoned");

            client.server.bound(3000, "verified");
            send(provider, strict);
            assertEquals(true, client.server.admission(0).get("require_verified"));
            send(provider, client.usageGate.guard());
            assertFalse(client.server.admission(1).containsKey("require_verified"));
            assertEquals(2, provider.requests().size());
        }
    }

    @Test
    void whatTheServerCannotBoundIsNotSent() {
        client.server.refuseUnbounded("model \"nope-1\" has no price", "server tools");
        try (FakeProvider provider = FakeProvider.answering(200, CHAT_RESPONSE)) {
            UnboundedRequestException refused =
                    assertThrows(UnboundedRequestException.class, () -> send(provider, client.usageGate.guard()));
            assertEquals(List.of("model \"nope-1\" has no price", "server tools"), refused.reasons());
            assertEquals(0, provider.requests().size());
        }
        client.expectFacts("reservation_abandoned");
    }

    @Test
    void anOldServerIsRefusedBeforeAnyDispatch() {
        client.server.old();
        try (FakeProvider provider = FakeProvider.answering(200, CHAT_RESPONSE)) {
            IncompatibleServerException measured =
                    assertThrows(IncompatibleServerException.class, () -> send(provider, client.usageGate.guard()));
            assertTrue(measured.toString().contains("measurement contract"), measured::toString);
            // It would admit this one, but could not read the usage afterwards.
            IncompatibleServerException stated = assertThrows(
                    IncompatibleServerException.class,
                    () -> send(provider, client.usageGate.guard().withBound(chatBound(1000))));
            assertTrue(stated.toString().contains("report contract"), stated::toString);
            assertEquals(0, provider.requests().size());
        }
        assertThrows(
                IncompatibleServerException.class,
                () -> client.usageGate.quote(
                        Usage.OPENAI, Usage.CHAT_COMPLETIONS, CHAT_REQUEST.getBytes(StandardCharsets.UTF_8)));
        client.expectFacts("reservation_abandoned", "reservation_abandoned");
    }

    @Test
    void aStatedBoundIsSentAsItAlwaysWas() {
        client.usageGate.reserve(chatBound(1000)).close();
        assertEquals(
                Set.of(
                        "reservation_id",
                        "logical_call_id",
                        "tags",
                        "provider",
                        "api",
                        "model",
                        "lease_seconds",
                        "bound_nano",
                        "bound_quality"),
                client.server.admission(0).keySet());
        assertEquals("provisional", client.server.admission(0).get("bound_quality"));
    }

    @Test
    void theServerQuotes() {
        client.server.bound(9_007_199_254_740_993L, "provisional");
        byte[] body = CHAT_REQUEST.getBytes(StandardCharsets.UTF_8);
        Quote quote = client.usageGate.quote(Usage.OPENAI, Usage.CHAT_COMPLETIONS, body);
        assertEquals(9_007_199_254_740_993L, quote.holdNano());
        assertEquals(BoundQuality.PROVISIONAL, quote.quality());
        assertEquals("gpt-4o-mini", quote.modelRequested());
        assertEquals("gpt-4o-mini-resolved", quote.model());
        assertEquals(11, quote.inputTokens());
        assertEquals(7, quote.outputTokens());
        assertEquals(List.of("prices are not verified"), quote.reasons());
        assertEquals(List.of("/v1/quotes"), client.server.calls());

        client.server.bound(4000, "provisional"); // the prices changed since
        try (Reservation reservation = client.usageGate.reserve(Bound.of(quote))) {
            assertEquals(4000, reservation.holdNano());
        }
        assertFalse(client.server.admission(0).containsKey("bound_nano"));

        client.server.refuseUnbounded("no price");
        assertThrows(
                UnboundedRequestException.class,
                () -> client.usageGate.quote(Usage.OPENAI, Usage.CHAT_COMPLETIONS, body));
        client.expectFacts("reservation_abandoned");
    }

    @Test
    void aQuoteWaitsNoLongerThanAnAdmission() {
        client.server.failAdmissions(503);
        long start = System.nanoTime();
        assertThrows(
                EnforcementUnavailableException.class,
                () -> client.usageGate.quote(
                        Usage.OPENAI, Usage.CHAT_COMPLETIONS, CHAT_REQUEST.getBytes(StandardCharsets.UTF_8)));
        assertTrue(client.server.calls().size() >= 2, "the quote was not repeated");
        assertTrue(Duration.ofNanos(System.nanoTime() - start).toSeconds() < 5);
    }

    @Test
    void aMeasuredBoundHasNoAmountBeforeAdmission() {
        Bound bound = Bound.measured(
                Usage.GOOGLE,
                Usage.GENERATE_CONTENT,
                "{\"model\":\"gemini-2.5-flash\",\"contents\":\"hi\"}".getBytes(StandardCharsets.UTF_8));
        assertThrows(IllegalStateException.class, bound::nano);
        assertThrows(IllegalStateException.class, bound::quality);
        assertNull(chatBound(1).requested());
        for (Map<String, String> invalid : List.of(Map.of("team", "a"), Map.of("service_tier", "two words"))) {
            assertThrows(IllegalArgumentException.class, () -> bound.withRequested(invalid));
            assertThrows(IllegalArgumentException.class, () -> chatBound(1).withRequested(invalid));
        }
        client.usageGate
                .reserve(bound.withRequested(Map.of("service_tier", "flex")))
                .close();
        assertTrue(client.server.received().get(0).contains("\"requested\":{\"service_tier\":\"flex\"}"));
    }

    @Test
    void aCallWithoutAGuardIsMeasuredAndReportedToo() throws Exception {
        byte[] request = "{\"model\":\"gemini-2.5-flash\",\"contents\":\"hi\"}".getBytes(StandardCharsets.UTF_8);
        byte[] answer = "{\"modelVersion\":\"gemini-2.5-flash\",\"usageMetadata\":{\"promptTokenCount\":2}}"
                .getBytes(StandardCharsets.UTF_8);
        Bound bound = Bound.measured(Usage.GOOGLE, Usage.GENERATE_CONTENT, request);
        try (Reservation reservation = client.usageGate.reserve(bound)) {
            assertEquals(MeterServer.BOUND_NANO, reservation.holdNano());
            byte[] received = reservation.run(RetryProfile.NONE, 0, attempt -> answer);
            Settlement settlement = Settlement.of(Usage.fromResponse(Usage.GOOGLE, Usage.GENERATE_CONTENT, received));
            assertEquals(Outcome.REPORTED, reservation.settle(settlement));
        }
        client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        String report = client.server.field("attempt_finished", "report").get(0);
        assertTrue(report.contains("promptTokenCount") && report.contains("protocol=google"), report);
    }

    private static final String SECRET = "PRIVATE";

    /** Every place where a request or an answer can hold content. */
    private static final Map<String, List<String>> SECRET_CALLS =
            Map.of(CHAT, List.of("""
                    {"model":"gpt-4o-mini","max_tokens":5,"user":"PRIVATE","metadata":{"PRIVATE":"PRIVATE"},\
                    "PRIVATE field":"PRIVATE","stop":"PRIVATE","messages":[{"role":"system","content":"PRIVATE"},\
                    {"role":"assistant","tool_calls":[{"id":"PRIVATE","function":{"name":"PRIVATE",\
                    "arguments":"{\\"PRIVATE\\":1}"}}]},{"role":"user","content":[{"type":"image_url",\
                    "image_url":{"url":"PRIVATE"}}]}],"tools":[{"type":"function","function":{"name":"PRIVATE",\
                    "description":"PRIVATE","parameters":{"PRIVATE":{}}}}],"response_format":{"type":"json_schema",\
                    "json_schema":{"name":"PRIVATE"}},"prediction":{"content":"PRIVATE"}}""", """
                    {"id":"PRIVATE","model":"gpt-4o-mini","service_tier":"PRIVATE text","choices":[{"finish_reason":\
                    "PRIVATE","message":{"content":"PRIVATE"}}],"usage":{"prompt_tokens":1,"completion_tokens":1,\
                    "note":"PRIVATE","service_tier":"PRIVATE text","PRIVATE field":3,"list":["PRIVATE"]}}"""), "/v1/responses", List.of("""
                    {"model":"gpt-4o-mini","max_output_tokens":5,"instructions":"PRIVATE","input":[{"role":"user",\
                    "content":"PRIVATE"},{"type":"reasoning","encrypted_content":"PRIVATE"}],\
                    "previous_response_id":"PRIVATE","tools":[{"type":"web_search","filters":"PRIVATE"}],\
                    "prompt_cache_options":{"ttl":"PRIVATE"}}""", """
                    {"id":"PRIVATE","model":"gpt-4o-mini","status":"PRIVATE text","output":[{"type":"PRIVATE text",\
                    "content":"PRIVATE"}],"error":{"message":"PRIVATE"},"usage":{"input_tokens":1,"output_tokens":1,\
                    "type":"PRIVATE text"}}"""), "/v1/messages", List.of("""
                    {"model":"claude-3-5-haiku-latest","max_tokens":5,"system":"PRIVATE","metadata":{"user_id":"PRIVATE"},\
                    "container":"PRIVATE","mcp_servers":[{"url":"PRIVATE","authorization_token":"PRIVATE"}],\
                    "messages":[{"role":"user","content":[{"type":"tool_use","input":{"PRIVATE":"PRIVATE"}}]}],\
                    "compaction":{"instructions":"PRIVATE"},"fallbacks":[{"model":"PRIVATE"}]}""", """
                    {"id":"PRIVATE","model":"claude-3-5-haiku-20241022","content":[{"text":"PRIVATE"}],"stop_sequence":\
                    "PRIVATE","usage":{"input_tokens":1,"output_tokens":1,"inference_geo":"PRIVATE text",\
                    "iterations":[{"type":"PRIVATE text","input_tokens":1}]}}"""));

    private static String spool(Path directory) throws IOException {
        StringBuilder content = new StringBuilder();
        try (Stream<Path> files = Files.walk(directory)) {
            for (Path file : files.filter(Files::isRegularFile).toList()) {
                content.append(new String(Files.readAllBytes(file), StandardCharsets.ISO_8859_1));
            }
        }
        return content.toString();
    }

    @Test
    void contentStaysInTheProcess() throws Exception {
        client.server.refuseFacts(true); // so that the spool still holds every fact
        String failure = "{\"error\":{\"type\":\"PRIVATE text\",\"code\":\"PRIVATE text\",\"message\":\"PRIVATE\"}}";
        String[] headers = {"Authorization", "Bearer PRIVATE", "X-Api-Key", "PRIVATE", "User-Agent", "PRIVATE"};
        List<String> settled = new ArrayList<>();
        for (Map.Entry<String, List<String>> call : SECRET_CALLS.entrySet()) {
            String body = call.getValue().get(0);
            String answer = call.getValue().get(1);
            String event = call.getKey().equals("/v1/responses")
                    ? "{\"type\":\"response.completed\",\"response\":" + answer + "}"
                    : call.getKey().equals("/v1/messages")
                            ? "{\"type\":\"message_start\",\"message\":" + answer + "}"
                            : answer;
            assertTrue(body.contains(SECRET) && answer.contains(SECRET));
            try (FakeProvider provider = new FakeProvider((request, out) -> {
                switch (request.number()) {
                    case 1 -> json(out, 500, failure, "Retry-After-Ms: 1", "X-Note: PRIVATE");
                    case 2 -> json(out, 200, answer, "X-Note: PRIVATE");
                    default -> stream(out, sse(event, "PRIVATE, not JSON", failure), false);
                }
            })) {
                Guard guard = client.usageGate
                        .guard()
                        .withHost(
                                provider.host(), call.getKey().equals("/v1/messages") ? Usage.ANTHROPIC : Usage.OPENAI)
                        .withOnSettled(result -> settled.add(result.toString()));
                for (int i = 0; i < 2; i++) {
                    try (ProviderResponse response =
                            guard.send(request(provider, call.getKey(), body, headers), transport)) {
                        assertTrue(new String(response.body().readAllBytes(), StandardCharsets.UTF_8).contains(SECRET));
                    }
                }
                assertEquals(3, provider.requests().size());
            }
        }
        String stored = spool(directory);
        assertTrue(stored.contains("\"outcome\":\"reported\""), "the spool was not read");
        assertFalse(stored.contains(SECRET), "the spool holds content");
        client.server.refuseFacts(false);
        client.flush();
        assertEquals(
                6,
                client.server.field("attempt_finished", "report").stream()
                        .filter(report -> !report.equals("null"))
                        .count());
        String received = String.join("\n", client.server.received());
        assertFalse(received.contains(SECRET), received);
        assertFalse(String.join("\n", settled).contains(SECRET));
        assertFalse(client.reported.toString().contains(SECRET), client.reported::toString);
    }

    @Test
    void refusalsDoNotQuoteTheRequest() {
        for (String body : List.of(
                "{\"PRIVATE\":",
                "[\"PRIVATE\"]",
                "{\"model\":\"m\",\"messages\":{\"PRIVATE\":1}}",
                "{\"model\":[\"PRIVATE\"],\"messages\":[]}",
                "{\"model\":\"m\",\"messages\":[],\"max_tokens\":\"PRIVATE\"}",
                "{\"model\":\"m\",\"messages\":[],\"service_tier\":\"PRIVATE text\"}")) {
            UnboundedRequestException refused = assertThrows(
                    UnboundedRequestException.class,
                    () -> client.usageGate.quote(
                            Usage.OPENAI, Usage.CHAT_COMPLETIONS, body.getBytes(StandardCharsets.UTF_8)));
            assertFalse(refused.toString().contains(SECRET), refused::toString);
            assertEquals(0, refused.status());
        }
        assertEquals(List.of(), client.server.calls());
    }
}
