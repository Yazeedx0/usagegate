package io.github.yazeedx0.usagegate;

import static io.github.yazeedx0.usagegate.testkit.TestClient.chatBound;
import static io.github.yazeedx0.usagegate.testkit.TestClient.chatUsage;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.testkit.MeterServer;
import io.github.yazeedx0.usagegate.testkit.TestClient;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import io.github.yazeedx0.usagegate.usage.UsageStatus;
import java.net.ConnectException;
import java.net.http.HttpHeaders;
import java.nio.file.Path;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class ReservationTest {
    @TempDir
    Path directory;

    private static ProviderException response(int status) {
        HttpHeaders headers = HttpHeaders.of(Map.of("Retry-After-Ms", List.of("1")), (name, value) -> true);
        return new ProviderException(Failure.response(status, headers, "server_error", null), null);
    }

    @Test
    void exactUsageIsSettledOnce() throws Exception {
        try (TestClient client = new TestClient(directory, config -> config.tags(Map.of("service", "search")))) {
            Reservation reservation = client.usageGate.reserve(
                    chatBound(1000), ReserveOptions.tags(Map.of("team", "a")).withCustomer("cust-A"));
            assertEquals("answer", reservation.run(RetryProfile.NONE, 0, attempt -> "answer"));
            assertEquals(Outcome.EXACT, reservation.settle(new Settlement(chatUsage(10, 20), 200, "req_1")));
            assertThrows(IllegalStateException.class, () -> reservation.settle(Settlement.of(null)));
            reservation.close();

            client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
            assertEquals(
                    Map.of("service", "search", "team", "a", "customer", "cust-A"),
                    Json.object(
                            client.server.facts("reservation_settled").get(0).get("tags")));
            assertEquals(List.of("exact"), client.server.field("attempt_finished", "outcome"));
            assertEquals(List.of("req_1"), client.server.field("attempt_finished", "provider_request_id"));
        }
    }

    @Test
    void deniedReservationIsAbandoned() {
        try (TestClient client = new TestClient(directory)) {
            client.server.deny(true);
            BudgetExceededException denied =
                    assertThrows(BudgetExceededException.class, () -> client.usageGate.reserve(chatBound(1000)));
            assertEquals(1000, denied.requestedNano());
            assertNotNull(denied.node());
            assertEquals("insufficient_headroom", denied.reason());
            client.expectFacts("reservation_abandoned");
        }
    }

    @Test
    void serverWithoutDecisionFailsClosed() {
        try (TestClient client = new TestClient(directory, config -> config.admissionTimeout(Duration.ofMillis(300)))) {
            client.server.failAdmissions(503);
            assertThrows(EnforcementUnavailableException.class, () -> client.usageGate.reserve(chatBound(1000)));
            assertTrue(client.server.calls().size() >= 2, "the admission was not repeated");
            client.expectFacts("reservation_abandoned"); // it may have committed: prove that nothing was sent
        }
    }

    @Test
    void interruptedAdmissionIsAbandoned() {
        try (TestClient client = new TestClient(directory)) {
            Thread.currentThread().interrupt();
            assertThrows(CallInterruptedException.class, () -> client.usageGate.reserve(chatBound(1000)));
            assertTrue(Thread.interrupted(), "the interrupt flag was lost");
            assertEquals(List.of(), client.server.calls());

            client.server.failAdmissions(503);
            Thread caller = Thread.currentThread();
            Thread watcher = new Thread(() -> {
                while (client.server.calls().isEmpty()) {
                    Thread.onSpinWait();
                }
                caller.interrupt();
            });
            watcher.start();
            assertThrows(CallInterruptedException.class, () -> client.usageGate.reserve(chatBound(1000)));
            assertTrue(Thread.interrupted(), "the interrupt flag was lost");
            client.expectFacts("reservation_abandoned");
        }
    }

    @Test
    void everyAttemptHasItsOwnIntentAndHold() throws Exception {
        try (TestClient client = new TestClient(directory)) {
            Reservation reservation = client.usageGate.reserve(chatBound(1000));
            reservation.run(RetryProfile.OPENAI, 3, attempt -> switch (attempt.number()) {
                case 1 -> throw response(500); // may be billed: the next attempt needs a second hold
                case 2 -> throw new ConnectException(); // never sent: its hold is free for the next attempt
                default -> "ok";
            });
            reservation.settle(Settlement.of(chatUsage(1, 1)));

            client.expectFacts(
                    "attempt_intent",
                    "attempt_finished",
                    "attempt_intent",
                    "attempt_finished",
                    "attempt_intent",
                    "attempt_finished",
                    "reservation_settled");
            assertEquals(
                    List.of("uncertain", "not_dispatched", "exact"),
                    client.server.field("attempt_finished", "outcome"));
            assertEquals(2000, client.server.held(reservation.id()));
            assertEquals(2000, reservation.holdNano());
            assertEquals(2, client.server.calls().size());
        }
    }

    @Test
    void deniedTopUpStopsRetries() {
        try (TestClient client = new TestClient(directory)) {
            AtomicInteger calls = new AtomicInteger();
            try (Reservation reservation = client.usageGate.reserve(chatBound(1000))) {
                assertThrows(
                        BudgetExceededException.class,
                        () -> reservation.run(RetryProfile.ANTHROPIC, 3, attempt -> {
                            calls.incrementAndGet();
                            client.server.deny(true);
                            throw response(529);
                        }));
            }
            assertEquals(1, calls.get());
            client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
        }
    }

    @Test
    void expiringReservationIsExtended() {
        try (TestClient client = new TestClient(directory)) {
            client.server.lease(Duration.ofSeconds(20));
            try (Reservation reservation = client.usageGate.reserve(chatBound(1000))) {
                client.server.lease(Duration.ofMinutes(10));
                reservation.begin().fail(new ConnectException());
                reservation.begin();
                assertEquals(
                        List.of("/v1/admissions", "/v1/admissions/" + reservation.id() + "/extend"),
                        client.server.calls());
                assertThrows(IllegalArgumentException.class, () -> reservation.extend(Duration.ofMillis(1500)));
            }
        }
    }

    @Test
    void unreportedAttemptIsUncertain() {
        try (TestClient client = new TestClient(directory)) {
            Reservation reservation = client.usageGate.reserve(chatBound(1000));
            Attempt attempt = reservation.begin();
            assertThrows(IllegalStateException.class, reservation::begin);
            reservation.close();
            assertThrows(IllegalStateException.class, attempt::succeed);
            client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
            assertEquals(List.of("uncertain"), client.server.field("attempt_finished", "outcome"));
        }
    }

    @Test
    void interruptedAttemptStaysUncertainAndIsNotRetried() {
        try (TestClient client = new TestClient(directory)) {
            AtomicInteger calls = new AtomicInteger();
            try (Reservation reservation = client.usageGate.reserve(chatBound(1000))) {
                assertThrows(
                        InterruptedException.class,
                        () -> reservation.run(RetryProfile.OPENAI, 5, attempt -> {
                            calls.incrementAndGet();
                            throw new InterruptedException();
                        }));
            }
            assertEquals(1, calls.get());
            client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled");
            assertEquals(List.of("uncertain"), client.server.field("attempt_finished", "outcome"));
            assertEquals(List.of("canceled"), client.server.field("attempt_finished", "error_class"));
        }
    }

    @Test
    void unusableUsageIsNeverZero() throws Exception {
        UsageRecord otherApi = new UsageRecord(
                Usage.OPENAI,
                Usage.RESPONSES,
                null,
                UsageStatus.COMPLETE,
                Map.of("input.text", 1L),
                Map.of(),
                List.of(),
                Map.of(),
                "response",
                List.of());
        UsageRecord missing = new UsageRecord(
                Usage.OPENAI,
                Usage.CHAT_COMPLETIONS,
                null,
                UsageStatus.MISSING,
                Map.of(),
                Map.of(),
                List.of("input.text"),
                Map.of(),
                "response",
                List.of());
        UsageRecord partial = new UsageRecord(
                Usage.OPENAI,
                Usage.CHAT_COMPLETIONS,
                null,
                UsageStatus.PARTIAL,
                Map.of(),
                Map.of("input.text", 5L),
                List.of("output.text"),
                Map.of(),
                "response",
                List.of());
        try (TestClient client = new TestClient(directory)) {
            for (UsageRecord usage : new UsageRecord[] {null, otherApi, missing, partial}) {
                Reservation reservation = client.usageGate.reserve(chatBound(1000));
                reservation.run(RetryProfile.NONE, 0, attempt -> "ok");
                assertEquals(
                        partial.equals(usage) ? Outcome.LOWER_BOUND : Outcome.UNCERTAIN,
                        reservation.settle(Settlement.of(usage)));
            }
        }
    }

    @Test
    void strictClientRefusesStatedBounds() {
        try (TestClient client = new TestClient(directory, config -> config.strict(true))) {
            assertThrows(UnboundedRequestException.class, () -> client.usageGate.reserve(chatBound(1000)));
            assertEquals(List.of(), client.server.calls());
        }
    }

    @Test
    void invalidArgumentsAreRefusedBeforeAnyCall() {
        assertThrows(
                IllegalArgumentException.class, () -> UsageGateConfig.builder("usagegate.internal", "k", directory));
        assertThrows(IllegalArgumentException.class, () -> UsageGateConfig.builder("http://x", "", directory));
        UsageGateConfig.Builder config = UsageGateConfig.builder("http://x/", MeterServer.API_KEY, directory);
        assertThrows(IllegalArgumentException.class, () -> config.spoolMaxBytes(1));
        assertThrows(IllegalArgumentException.class, () -> config.lease(Duration.ofHours(2)));
        assertThrows(IllegalArgumentException.class, () -> config.admissionTimeout(Duration.ZERO));
        assertThrows(IllegalArgumentException.class, () -> config.tags(Map.of("team", "*")));
        assertTrue(!config.build().toString().contains(MeterServer.API_KEY), "the API key is printed");

        assertThrows(IllegalArgumentException.class, () -> chatBound(0));
        assertThrows(IllegalArgumentException.class, () -> chatBound(Long.MAX_VALUE));
        assertThrows(IllegalArgumentException.class, () -> Bound.manual(1, "openai", "responses", ""));
        assertThrows(IllegalArgumentException.class, () -> Bound.manual(1, "openai", "responses", "\uD800"));
        assertThrows(
                IllegalArgumentException.class,
                () -> ReserveOptions.customer("a").withLogicalCallId("x"));
    }

    @Test
    void closedClientRefusesCalls() {
        TestClient client = new TestClient(directory);
        assertTrue(client.usageGate.close(Duration.ofSeconds(5)));
        assertThrows(SpoolUnavailableException.class, () -> client.usageGate.reserve(chatBound(1)));
        assertThrows(SpoolUnavailableException.class, () -> client.usageGate.flush(Duration.ZERO));
        assertTrue(client.usageGate.close(Duration.ofSeconds(5)));
        assertEquals(List.of(), client.reported);
        client.close();
    }
}
