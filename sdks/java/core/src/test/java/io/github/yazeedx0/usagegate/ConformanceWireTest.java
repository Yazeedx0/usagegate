package io.github.yazeedx0.usagegate;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.sun.net.httpserver.HttpServer;
import io.github.yazeedx0.usagegate.Fixtures.Case;
import io.github.yazeedx0.usagegate.internal.Fact;
import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.ServerConnection;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.testkit.TestClient;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import io.github.yazeedx0.usagegate.usage.UsageStatus;
import java.io.IOException;
import java.net.ConnectException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketTimeoutException;
import java.net.http.HttpClient;
import java.net.http.HttpHeaders;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/** The shared fixtures for facts, retries, errors and admissions. */
class ConformanceWireTest {
    private static final String CONTRACTS = "UsageGate-Contracts";
    private static final Map<String, String> CURRENT = Map.of(CONTRACTS, "measurement=1, report=1");

    private static void expectEncoding(Fact fact, Case position, String json, @Nullable String hash) throws Exception {
        String encoded = new String(
                fact.encode(position.text("instance_id"), position.integer("local_seq")), StandardCharsets.UTF_8);
        assertEquals(json, encoded);
        if (hash != null) {
            expectHash(hash, encoded);
        }
    }

    private static void expectHash(String hash, String encoded) throws Exception {
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(encoded.getBytes(StandardCharsets.UTF_8));
        assertEquals(hash, HexFormat.of().formatHex(digest));
    }

    private static Fact withEventId(Fact fact, String eventId) {
        return new Fact(eventId, fact.kind(), fact.reservationId(), fact.sequence(), fact.occurredAt(), fact.details());
    }

    @Test
    void facts() throws Exception {
        Case data = Fixtures.load("facts.json");
        Case raw = data.child("attempt_finished");
        Case usage = raw.child("usage");
        UsageRecord record = new UsageRecord(
                usage.text("provider"),
                usage.text("api"),
                usage.text("model"),
                UsageStatus.COMPLETE,
                usage.counts("confirmed"),
                Map.of(),
                List.of(),
                usage.textMap("attributes"),
                usage.text("source"),
                List.of("notes stay local"));
        assertEquals("complete", usage.text("status"));
        Fact finished = withEventId(
                Fact.finished(
                        raw.text("reservation_id"),
                        raw.integer("sequence"),
                        raw.time("occurred_at"),
                        new Fact.Finish(
                                (int) raw.integer("attempt_no"),
                                raw.text("intent_id"),
                                raw.text("outcome"),
                                (int) raw.integer("http_status"),
                                raw.text("provider_request_id"),
                                null,
                                new Fact.PricedUsage(
                                        record, usage.text("model_requested"), usage.textMap("requested")))),
                raw.text("event_id"));
        expectEncoding(finished, raw, data.text("expected_canonical_json"), data.text("expected_payload_hash"));
        Case duplicate = data.child("duplicate_delivery");
        assertEquals(duplicate.text("event_id"), finished.eventId());
        expectEncoding(
                finished, raw, data.text("expected_canonical_json"), duplicate.text("second_delivery_payload_hash"));

        Case reported = data.child("attempt_reported");
        Case reportedFact = reported.child("fact");
        Case report = reportedFact.child("report");
        Case reportFields = new Case(Map.of(
                "model", report.text("model"),
                "service_tier", report.text("service_tier"),
                "usage", Json.object(report.raw("usage"))));
        Fact withReport = withEventId(
                Fact.finished(
                        reportedFact.text("reservation_id"),
                        reportedFact.integer("sequence"),
                        reportedFact.time("occurred_at"),
                        new Fact.Finish(
                                (int) reportedFact.integer("attempt_no"),
                                reportedFact.text("intent_id"),
                                reportedFact.text("outcome"),
                                (int) reportedFact.integer("http_status"),
                                reportedFact.text("provider_request_id"),
                                null,
                                new Fact.PricedUsage(
                                        Usage.fromResponse(
                                                report.text("provider"),
                                                report.text("api"),
                                                Json.compact(reportFields.fields())
                                                        .getBytes(StandardCharsets.UTF_8)),
                                        report.text("model_requested"),
                                        report.textMap("requested")))),
                reportedFact.text("event_id"));
        // The fixture names no SDK that exists.
        expectEncoding(
                withReport,
                reportedFact,
                reported.text("expected_canonical_json").replace(report.text("sdk"), "usagegate-java 0.1.0"),
                null);
        expectHash(
                reported.text("expected_payload_hash"),
                new String(
                                withReport.encode(reportedFact.text("instance_id"), reportedFact.integer("local_seq")),
                                StandardCharsets.UTF_8)
                        .replace("usagegate-java 0.1.0", report.text("sdk")));

        Case settled = data.child("reservation_settled");
        Case fact = settled.child("fact");
        expectEncoding(
                withEventId(
                        Fact.settled(
                                fact.text("reservation_id"),
                                fact.integer("sequence"),
                                fact.time("occurred_at"),
                                (int) fact.integer("attempts"),
                                fact.textMap("tags")),
                        fact.text("event_id")),
                fact,
                settled.text("expected_canonical_json"),
                settled.text("expected_payload_hash"));
    }

    private static RetryProfile profile(Case item) {
        return switch (item.text("profile")) {
            case "openai" -> RetryProfile.OPENAI;
            case "anthropic" -> RetryProfile.ANTHROPIC;
            case "no_retry" -> RetryProfile.NONE;
            default -> throw new AssertionError("unknown profile " + item.text("profile"));
        };
    }

    private static Failure failure(Case item) {
        Map<String, List<String>> headers = new HashMap<>();
        item.textMap("headers").forEach((name, value) -> headers.put(name, List.of(value)));
        return new Failure(
                item.has("status") ? (int) item.integer("status") : 0,
                HttpHeaders.of(headers, (name, value) -> true),
                item.flag("transport"),
                false,
                "",
                null);
    }

    private static double decimal(Case item, String name) {
        return Double.parseDouble(Json.compact(item.raw(name)));
    }

    @Test
    void retries() throws Exception {
        Case data = Fixtures.load("retry.json");
        for (Case item : data.cases("should_retry")) {
            assertEquals(item.flag("expected"), profile(item).shouldRetry(failure(item)), item::id);
        }
        for (Case item : data.cases("delays")) {
            Duration delay = profile(item)
                    .delay(
                            (int) item.integer("retries_taken"),
                            failure(item),
                            decimal(item, "sample"),
                            Clock.systemUTC());
            assertEquals(Math.round(decimal(item, "expected") * 1000), delay.toMillis(), item::id);
        }
    }

    private record Answer(int status, Map<String, String> headers, String body) {}

    /** Serves the answers in order, repeats the last one, and records the request bodies. */
    private static final class Script implements AutoCloseable {
        final List<String> bodies = new ArrayList<>();
        private final HttpServer http =
                HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);

        Script(Answer... answers) throws IOException {
            http.createContext("/v1/admissions", exchange -> {
                bodies.add(new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8));
                Answer answer = answers[Math.min(bodies.size(), answers.length) - 1];
                answer.headers().forEach(exchange.getResponseHeaders()::set);
                byte[] body = answer.body().getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(answer.status(), body.length);
                exchange.getResponseBody().write(body);
                exchange.close();
            });
            http.start();
        }

        AdmissionClient client() {
            String url = "http://127.0.0.1:" + http.getAddress().getPort();
            return new AdmissionClient(
                    new ServerConnection(HttpClient.newHttpClient(), url, "k"), Duration.ofSeconds(5), () -> {});
        }

        @Override
        public void close() {
            http.stop(0);
        }
    }

    private static AdmissionClient.Request request(String reservationId) {
        return request(reservationId, TestClient.chatBound(1_000_000_000));
    }

    private static AdmissionClient.Request request(String reservationId, Bound bound) {
        return new AdmissionClient.Request(
                reservationId,
                "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d",
                Map.of(),
                bound,
                false,
                Duration.ofMinutes(10),
                null);
    }

    @Test
    void admissionErrors() throws Exception {
        Case data = Fixtures.load("errors.json");
        Case retry = data.child("admission_retry_sequence");
        String reservationId = retry.child("response").text("reservation_id");
        for (Case item : data.cases("admission_http_errors")) {
            Case expected = item.child("expected");
            assertEquals("AdmissionRejected", expected.text("name"));
            try (Script server =
                    new Script(new Answer((int) item.integer("status"), Map.of(), Json.compact(item.raw("body"))))) {
                AdmissionRejectedException rejected = assertThrows(
                        AdmissionRejectedException.class, () -> server.client().admit(request(reservationId)));
                assertEquals(expected.integer("status"), rejected.status());
                assertEquals(expected.text("code"), rejected.code());
                assertEquals(expected.text("message"), rejected.detail());
            }
        }
        try (Script server = new Script(
                new Answer((int) retry.integer("first_status"), retry.textMap("first_headers"), ""),
                new Answer((int) retry.integer("second_status"), CURRENT, Json.compact(retry.raw("response"))))) {
            assertEquals(
                    1_000_000_000, server.client().admit(request(reservationId)).holdNano());
            assertEquals(retry.integer("expected_request_count"), server.bodies.size());
            assertEquals(server.bodies.get(0), server.bodies.get(1));
        }
        Case denial = data.child("admission_denied");
        Case expected = denial.child("expected");
        assertEquals("BudgetExceeded", expected.text("name"));
        try (Script server = new Script(new Answer(200, CURRENT, Json.compact(denial.raw("body"))))) {
            BudgetExceededException denied = assertThrows(
                    BudgetExceededException.class,
                    () -> server.client().admit(request(denial.child("body").text("reservation_id"))));
            assertEquals(expected.text("node"), denied.node());
            assertEquals(expected.text("reason"), denied.reason());
            assertEquals(expected.integer("requested_nano"), denied.requestedNano());
        }
    }

    @Test
    void contracts() throws Exception {
        String reservationId = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e";
        Bound measured = Bound.measured(
                Usage.OPENAI,
                Usage.CHAT_COMPLETIONS,
                "{\"model\":\"gpt-4o-mini\",\"messages\":[]}".getBytes(StandardCharsets.UTF_8));
        for (Case item : Fixtures.load("errors.json").cases("contracts")) {
            Map<String, @Nullable Object> body =
                    new HashMap<>(item.child("body").fields());
            if (item.integer("status") == 200) {
                body.put("reservation_id", reservationId);
            }
            Answer answer = new Answer((int) item.integer("status"), item.textMap("headers"), Json.compact(body));
            try (Script server = new Script(answer)) {
                AdmissionClient client = server.client();
                String expected = item.optionalText("expected");
                if (expected == null) {
                    AdmissionClient.Admitted admitted = client.admit(request(reservationId, measured));
                    assertEquals(item.child("body").integer("bound_nano"), admitted.boundNano(), item.id());
                    continue;
                }
                UsageGateException error = assertThrows(
                        UsageGateException.class, () -> client.admit(request(reservationId, measured)), item.id());
                Class<?> type = switch (expected) {
                    case "UnboundedRequest" -> {
                        UnboundedRequestException unbounded = (UnboundedRequestException) error;
                        assertEquals(List.of("model cannot be priced"), unbounded.reasons());
                        assertEquals(422, unbounded.status());
                        assertEquals("unbounded_request", unbounded.code());
                        yield UnboundedRequestException.class;
                    }
                    case "AdmissionRejected" -> AdmissionRejectedException.class;
                    case "IncompatibleServer" -> IncompatibleServerException.class;
                    default -> throw new AssertionError("unhandled expectation " + expected);
                };
                assertEquals(type, error.getClass(), item.id());
                assertEquals(1, server.bodies.size(), item.id());
            }
        }
    }

    @Test
    void contractVersionsAreReadFromAnyHeaderShape() {
        for (String header : List.of(
                "measurement=1, report=1", "report=2,measurement=12", " other , x=y=z,measurement=1 ,, report=1")) {
            ServerConnection.Reply reply = new ServerConnection.Reply(200, null, header, new byte[0]);
            assertTrue(reply.reads("measurement") >= 1, header);
            assertTrue(reply.reads("report") >= 1, header);
        }
        for (String header :
                List.of("", "measurement", "measurement=", "measurement=x", "measurement=-1", "measurements=1")) {
            assertEquals(0, new ServerConnection.Reply(200, null, header, new byte[0]).reads("measurement"), header);
        }
    }

    @Test
    void outcomes() throws Exception {
        Case data = Fixtures.load("errors.json");
        for (Case item : data.cases("outcome_classification")) {
            Case error = item.child("error");
            String cause = error.optionalText("cause_code");
            Throwable thrown;
            if (cause != null) {
                thrown = switch (cause) {
                    case "ECONNREFUSED" -> new IOException("request failed", new ConnectException());
                    case "UND_ERR_CONNECT_TIMEOUT" ->
                        new IOException("request failed", new SocketTimeoutException("Connect timed out"));
                    default -> throw new AssertionError("unhandled cause " + cause);
                };
            } else if (error.has("status")) {
                thrown = new ProviderException(
                        Failure.response(
                                (int) error.integer("status"),
                                HttpHeaders.of(Map.of(), (name, value) -> true),
                                String.valueOf(error.optionalText("error_type")),
                                null),
                        null);
            } else if (error.text("name").equals("APITimeoutError")) {
                thrown = new IOException("request failed", new SocketTimeoutException("Read timed out"));
            } else {
                thrown = new IllegalStateException(error.text("name"));
            }
            Outcome outcome = NonBillable.classify(
                    Failure.of(thrown), Usage.OPENAI, Usage.CHAT_COMPLETIONS, List.of(), Instant.now());
            assertEquals(item.text("expected"), outcome.wire(), item::id);
        }
        Case registry = data.child("non_billable_registry");
        NonBillable entry = NonBillable.parse(registry.raw("entry"));
        Failure rejection = Failure.response(
                (int) entry.httpStatus(), HttpHeaders.of(Map.of(), (name, value) -> true), entry.errorType(), null);
        for (String moment : List.of("inside", "expired")) {
            Outcome outcome = NonBillable.classify(
                    rejection, entry.provider(), entry.api(), List.of(entry), registry.time("at_" + moment));
            assertEquals(registry.text("expected_" + moment), outcome.wire(), moment);
        }
        assertEquals(List.of(), NonBillable.builtin());
    }

    private static ReserveOptions options(Case item) {
        ReserveOptions options = ReserveOptions.tags(item.textMap("tags"));
        String customer = item.optionalText("customer");
        return customer == null ? options : options.withCustomer(customer);
    }

    @Test
    void lifecycle(@TempDir Path directory) throws Exception {
        Case data = Fixtures.load("lifecycle.json");
        Case identity = data.child("customer_identity");
        for (String name : List.of("valid", "untouched_tags")) {
            Case item = identity.child(name);
            assertEquals(item.textMap("expected_tags"), options(item).effectiveTags(Map.of()), name);
        }
        for (String name : List.of("conflicting", "invalid_customer")) {
            Case item = identity.child(name);
            assertThrows(IllegalArgumentException.class, () -> options(item).effectiveTags(Map.of()), name);
        }

        Case spec = data.child("admission_request");
        Map<String, String> tags = options(spec).effectiveTags(Map.of());
        assertEquals(spec.textMap("expected_tags"), tags);
        Bound bound =
                Bound.manual(spec.integer("bound_nano"), spec.text("provider"), spec.text("api"), spec.text("model"));
        assertEquals(spec.text("bound_quality"), bound.quality().wire());
        Map<String, @Nullable Object> body = new AdmissionClient.Request(
                        spec.text("reservation_id"),
                        spec.text("logical_call_id"),
                        tags,
                        bound,
                        false,
                        Duration.ofSeconds(spec.integer("lease_seconds")),
                        spec.text("customer"))
                .body();
        Set<String> keys = new TreeSet<>(spec.texts("expected_body_keys"));
        assertEquals(keys, new TreeSet<>(body.keySet()));
        assertTrue(Json.canonical(body).contains(spec.text("expected_json_contains")));

        Case measured = data.child("measured_admission_request");
        Bound measuredBound = Bound.measured(
                measured.text("provider"),
                measured.text("api"),
                ("{\"model\":\"" + measured.text("model")
                                + "\",\"max_tokens\":64,\"messages\":[{\"role\":\"user\",\"content\":\"hello\"}]}")
                        .getBytes(StandardCharsets.UTF_8));
        Map<String, @Nullable Object> measuredBody = new AdmissionClient.Request(
                        measured.text("reservation_id"),
                        measured.text("logical_call_id"),
                        options(measured).effectiveTags(Map.of()),
                        measuredBound,
                        false,
                        Duration.ofSeconds(measured.integer("lease_seconds")),
                        measured.text("customer"))
                .body();
        Map<String, @Nullable Object> expectedBody = new HashMap<>();
        for (String key : measured.texts("expected_body_keys")) {
            expectedBody.put(key, measured.raw(key));
        }
        expectedBody.put("tags", measured.raw("expected_tags"));
        assertEquals(Json.canonical(expectedBody), Json.canonical(measuredBody));
    }
}
