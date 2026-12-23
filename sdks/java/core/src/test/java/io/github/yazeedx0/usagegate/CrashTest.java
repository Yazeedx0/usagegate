package io.github.yazeedx0.usagegate;

import static io.github.yazeedx0.usagegate.testkit.TestClient.chatBound;
import static io.github.yazeedx0.usagegate.testkit.TestClient.chatUsage;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.testkit.MeterServer;
import io.github.yazeedx0.usagegate.testkit.TestClient;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

/** Kills a real process and checks what its successor makes of the spool. */
class CrashTest {
    /** Leaves one reservation in each state and waits to be killed. */
    static final class Worker {
        private Worker() {}

        public static void main(String[] arguments) throws Exception {
            UsageGate usageGate =
                    UsageGate.open(UsageGateConfig.builder(arguments[0], MeterServer.API_KEY, Path.of(arguments[1]))
                            .onError(problem -> {})
                            .build());
            Reservation admitted = usageGate.reserve(chatBound(1000));
            Reservation dispatched = usageGate.reserve(chatBound(1000));
            dispatched.begin();
            Reservation settled = usageGate.reserve(chatBound(1000));
            settled.run(RetryProfile.NONE, 0, attempt -> "ok");
            settled.settle(Settlement.of(chatUsage(3, 4)));
            System.out.println("ready " + admitted.id() + " " + dispatched.id() + " " + settled.id());
            Thread.sleep(Long.MAX_VALUE);
        }
    }

    @Test
    void aSuccessorRecoversAKilledProcess(@TempDir Path directory) throws Exception {
        List<Throwable> reported = new ArrayList<>();
        try (MeterServer server = new MeterServer()) {
            server.refuseFacts(true); // the worker cannot ship anything itself
            Process worker = new ProcessBuilder(
                            Path.of(System.getProperty("java.home"), "bin", "java")
                                    .toString(),
                            "-cp",
                            System.getProperty("java.class.path"),
                            Worker.class.getName(),
                            server.url(),
                            directory.toString())
                    .redirectError(ProcessBuilder.Redirect.DISCARD)
                    .start();
            UsageGate early;
            String[] ids;
            try (BufferedReader output =
                    new BufferedReader(new InputStreamReader(worker.getInputStream(), StandardCharsets.UTF_8))) {
                String line = output.readLine();
                assertNotNull(line, "the worker failed");
                ids = line.split(" ", -1);
                assertEquals("ready", ids[0]);

                server.refuseFacts(false);
                early = TestClient.open(server, directory, config -> config, reported);
                assertTrue(early.flush(Duration.ofSeconds(20)));
                // The worker may ship its own facts by now, but nobody may release its reservations.
                assertEquals(List.of(), server.facts("reservation_released"), "a live process was adopted");
                server.refuseFacts(true);
            } finally {
                worker.destroyForcibly().waitFor();
            }

            server.refuseFacts(false);
            UsageGate successor = TestClient.open(server, directory, config -> config, reported);
            assertTrue(successor.flush(Duration.ofSeconds(20)), () -> "not shipped: " + reported);

            Map<String, List<String>> kinds = new HashMap<>();
            for (Map<String, @Nullable Object> fact : server.facts()) {
                kinds.computeIfAbsent(String.valueOf(fact.get("reservation_id")), id -> new ArrayList<>())
                        .add(String.valueOf(fact.get("kind")));
            }
            assertEquals(
                    Map.of(
                            ids[1], List.of("reservation_released"),
                            ids[2], List.of("attempt_intent"),
                            ids[3], List.of("attempt_intent", "attempt_finished", "reservation_settled")),
                    kinds);
            Map<String, @Nullable Object> evidence =
                    Json.object(server.facts("reservation_released").get(0).get("evidence"));
            assertNotNull(evidence);
            assertEquals(5, MeterServer.number(evidence.get("highest_local_seq")));
            assertEquals(List.of(), server.problems());

            assertTrue(successor.close(Duration.ofSeconds(5)));
            assertTrue(early.close(Duration.ofSeconds(5)));
            try (Stream<Path> files = Files.list(directory.resolve("java"))) {
                assertEquals(List.of(), files.toList(), "files were left behind");
            }
        }
    }
}
