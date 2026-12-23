package io.github.yazeedx0.usagegate.internal;

import static org.junit.jupiter.api.Assertions.assertArrayEquals;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.testkit.MeterServer;
import java.io.IOException;
import java.net.http.HttpClient;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileSystems;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.PathMatcher;
import java.nio.file.attribute.PosixFilePermissions;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.Statement;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.stream.Stream;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class SpoolTest {
    @TempDir
    Path directory;

    private final MeterServer server = new MeterServer();
    private final List<IOException> reported = Collections.synchronizedList(new ArrayList<>());
    private final List<Spool> spools = new ArrayList<>();

    @AfterEach
    void close() throws Exception {
        for (Spool spool : spools) {
            try {
                spool.close();
            } catch (SpoolException alreadyClosed) {
                assertEquals(SpoolException.Kind.CLOSED, alreadyClosed.kind());
            }
        }
        server.close();
    }

    private Spool open() throws IOException {
        ServerConnection connection =
                new ServerConnection(HttpClient.newHttpClient(), server.url(), MeterServer.API_KEY);
        Spool spool = Spool.open(directory, Spool.DEFAULT_BYTES, connection, Clock.systemUTC(), reported::add);
        spools.add(spool);
        return spool;
    }

    private void flush(Spool spool) throws Exception {
        assertTrue(spool.flush(Duration.ofSeconds(20)), "not shipped: " + reported);
        assertEquals(List.of(), server.problems());
    }

    private static Fact intent(String id) {
        return Fact.intent(id, 1, Instant.now(), 1, Uuid7.next());
    }

    private static Fact settled(String id) {
        return Fact.settled(id, 2, Instant.now(), 1, Map.of());
    }

    private interface Work {
        void run(SpoolStore store) throws Exception;
    }

    /** Leaves a file as a killed process would: locked by nobody, not retired. */
    private Path abandoned(long maxBytes, Work work) throws Exception {
        Path parent = Files.createDirectories(directory.resolve(Spool.SUBDIRECTORY));
        Path path = parent.toRealPath().resolve(Uuid7.next() + SpoolStore.SUFFIX);
        SpoolStore store = SpoolStore.create(path, "java-dead", maxBytes);
        try {
            work.run(store);
        } finally {
            store.close(false);
        }
        return path;
    }

    private List<Path> files() throws IOException {
        try (Stream<Path> files = Files.list(directory.resolve(Spool.SUBDIRECTORY))) {
            return files.toList();
        }
    }

    @Test
    void otherSystemsAreRefused() throws Exception {
        Spool.requireSupportedSystem("Linux");
        Spool.requireSupportedSystem("Mac OS X");
        assertThrows(IOException.class, () -> Spool.requireSupportedSystem("Windows 11"));
    }

    @Test
    void settingsMakeEveryCommitDurable() throws Exception {
        abandoned(Spool.DEFAULT_BYTES, store -> {
            assertEquals("wal", store.pragma("journal_mode"));
            assertEquals("2", store.pragma("synchronous"));
            assertEquals("1", store.pragma("fullfsync"));
            assertEquals("1", store.pragma("checkpoint_fullfsync"));
            assertEquals("rw-------", PosixFilePermissions.toString(Files.getPosixFilePermissions(store.path())));
        });
    }

    @Test
    void fullSpoolRefusesNewWorkButRecordsResults() throws Exception {
        Path path = abandoned(Spool.DEFAULT_BYTES, store -> store.append(intent("a")));
        SpoolStore full = SpoolStore.adopt(path, 1);
        assertNotNull(full);
        try {
            assertEquals(
                    SpoolException.Kind.FULL,
                    assertThrows(SpoolException.class, () -> full.track("b")).kind());
            assertEquals(
                    SpoolException.Kind.FULL,
                    assertThrows(SpoolException.class, () -> full.append(intent("b")))
                            .kind());
            full.append(settled("a"));
            assertEquals(new SpoolStore.Counts(2, 0, 0), full.counts());
        } finally {
            full.close(false);
        }
    }

    @Test
    void appendIsAtomic() throws Exception {
        abandoned(Spool.DEFAULT_BYTES, store -> {
            store.track("a");
            Fact oversized = Fact.finished(
                    "a",
                    2,
                    Instant.now(),
                    new Fact.Finish(1, "x".repeat(SpoolStore.MAX_BATCH_BYTES), "uncertain", 0, null, null, null));
            assertThrows(SpoolException.class, () -> store.append(intent("a"), oversized));
            assertEquals(new SpoolStore.Counts(0, 1, 0), store.counts());
            store.append(intent("a"));
            SpoolStore.Batch batch = store.batch();
            assertNotNull(batch);
            assertEquals(1, batch.end());
            assertTrue(new String(batch.body(), StandardCharsets.UTF_8).contains("\"local_seq\":1"));
        });
    }

    @Test
    void batchesStayWithinTheServerLimits() throws Exception {
        abandoned(Spool.DEFAULT_BYTES, store -> {
            int total = SpoolStore.MAX_BATCH_FACTS + 5;
            Fact[] facts = new Fact[total];
            Arrays.setAll(facts, i -> Fact.settled(Uuid7.next(), 1, Instant.now(), 1, Map.of("k", "v".repeat(2000))));
            store.append(facts);
            int shipped = 0;
            for (SpoolStore.Batch batch = store.batch(); batch != null; batch = store.batch()) {
                List<?> items = Json.list(Json.parse(batch.body()));
                assertNotNull(items);
                assertTrue(items.size() <= SpoolStore.MAX_BATCH_FACTS);
                assertTrue(batch.body().length <= SpoolStore.MAX_BATCH_BYTES);
                shipped += items.size();
                store.acknowledge(batch.end());
            }
            assertEquals(total, shipped);
        });
    }

    @Test
    void factsSurviveAnOutage() throws Exception {
        server.refuseFacts(true);
        Spool spool = open();
        spool.append(intent("a"));
        assertFalse(spool.flush(Duration.ofMillis(200)));
        assertEquals(1, reported.size(), () -> "reported " + reported);
        assertEquals(1, spool.close());

        server.refuseFacts(false);
        flush(open());
        assertEquals(List.of("attempt_intent"), server.kinds());
    }

    @Test
    void adoptionReleasesOnlyUndispatchedReservations() throws Exception {
        Path path = abandoned(Spool.DEFAULT_BYTES, store -> {
            store.track("waiting");
            store.track("dispatched");
            store.append(intent("dispatched"));
        });
        Spool spool = open();
        flush(spool);
        assertEquals(List.of("attempt_intent", "reservation_released"), server.kinds());
        Map<String, ?> released = server.facts("reservation_released").get(0);
        assertEquals("waiting", released.get("reservation_id"));
        Map<String, ?> evidence = Json.object(released.get("evidence"));
        assertNotNull(evidence);
        assertEquals("java-dead", evidence.get("spool_instance_id"));
        assertEquals(2, MeterServer.number(evidence.get("highest_local_seq")));
        assertFalse(Files.exists(path), "the adopted file was not retired");
        assertEquals(List.of(), reported);
        assertEquals(0, spool.close());
        assertEquals(List.of(), files());
    }

    @Test
    void factsOfOlderReleasesShipUnchanged() throws Exception {
        // Written before reports existed. The server compares repeated facts by their bytes.
        String id = Uuid7.next();
        String finished = "{\"attempt_no\":1,\"error_class\":null,\"event_id\":\"" + Uuid7.next()
                + "\",\"http_status\":200,\"instance_id\":\"java-dead\",\"intent_id\":\"" + Uuid7.next()
                + "\",\"kind\":\"attempt_finished\",\"local_seq\":2,\"occurred_at\":\"2026-12-01T12:00:00+00:00\","
                + "\"outcome\":\"exact\",\"provider_request_id\":\"req_1\",\"reservation_id\":\"" + id
                + "\",\"sequence\":2,\"usage\":{\"api\":\"chat.completions\",\"attributes\":{\"service_tier\":\"default\"},"
                + "\"confirmed\":{\"input.text\":9007199254740993,\"output.text\":4},\"lower_bounds\":{},\"model\":\"m\","
                + "\"model_requested\":\"m\",\"occurred_at\":\"2026-12-01T12:00:00+00:00\",\"provider\":\"openai\","
                + "\"requested\":{},\"source\":\"response\",\"status\":\"complete\",\"unknown\":[]},\"v\":1}";
        Path path = abandoned(Spool.DEFAULT_BYTES, store -> store.append(intent(id), settled(id)));
        try (Connection connection = DriverManager.getConnection("jdbc:sqlite:" + path);
                PreparedStatement update = connection.prepareStatement("UPDATE queue SET body = ? WHERE seq = 2")) {
            update.setBytes(1, finished.getBytes(StandardCharsets.UTF_8));
            assertEquals(1, update.executeUpdate());
        }
        flush(open());
        assertEquals(List.of("attempt_intent", "attempt_finished"), server.kinds());
        assertTrue(server.received().get(0).contains(finished), () -> "changed: " + server.received());
        assertEquals(List.of(), reported);
    }

    @Test
    void reportsNameThisRelease() throws Exception {
        String project = Files.readString(Path.of("pom.xml"));
        int start = project.indexOf("<version>") + "<version>".length();
        assertEquals("usagegate-java " + project.substring(start, project.indexOf("</version>", start)), Fact.SDK);
    }

    @Test
    void aLiveSpoolIsNotAdopted() throws Exception {
        Path path = directory.toRealPath().resolve("x" + SpoolStore.SUFFIX);
        SpoolStore live = SpoolStore.create(path, "java-live", Spool.DEFAULT_BYTES);
        assertNull(SpoolStore.adopt(path, Spool.DEFAULT_BYTES));
        live.close(false);
        SpoolStore adopted = SpoolStore.adopt(path, Spool.DEFAULT_BYTES);
        assertNotNull(adopted);
        adopted.close(true);
    }

    private static void removeFact(Path path) throws Exception {
        try (Connection connection = DriverManager.getConnection("jdbc:sqlite:" + path);
                Statement statement = connection.createStatement()) {
            statement.execute("DELETE FROM queue WHERE seq = 2");
        }
    }

    private static void overwrite(Path path) throws Exception {
        byte[] content = Files.readAllBytes(path);
        Arrays.fill(content, 100, content.length, (byte) 0x5a);
        Files.write(path, content);
    }

    @Test
    void damagedSpoolsAreReportedAndKept() throws Exception {
        Work threeFacts = store -> {
            store.track("waiting");
            store.append(intent("a"), intent("b"), intent("c"));
        };
        Path gap = abandoned(Spool.DEFAULT_BYTES, threeFacts);
        removeFact(gap);
        Path garbage = abandoned(Spool.DEFAULT_BYTES, threeFacts);
        overwrite(garbage);
        byte[] before = Files.readAllBytes(garbage);

        Spool spool = open();
        spool.append(intent("d")); // the damage of another file does not stop this process
        flush(spool);
        assertEquals(List.of("d"), server.field("attempt_intent", "reservation_id"));
        assertEquals(2, reported.size(), () -> "reported " + reported);
        for (IOException problem : reported) {
            assertTrue(
                    problem.getCause() instanceof SpoolException damaged
                            && damaged.kind() == SpoolException.Kind.DAMAGED,
                    problem::toString);
        }
        assertTrue(Files.exists(gap));
        assertArrayEquals(before, Files.readAllBytes(garbage));
    }

    @Test
    void foreignSpoolsAreIgnored() throws Exception {
        Path parent = Files.createDirectories(directory.resolve(Spool.SUBDIRECTORY));
        List<Path> foreign = List.of(
                directory.resolve("a.spool.sqlite3"),
                parent.resolve("b.spool.sqlite3"),
                parent.resolve("c.gospool.sqlite3"));
        for (Path path : foreign) {
            Files.writeString(path, "another SDK");
        }
        Spool spool = open();
        flush(spool);
        assertEquals(0, spool.close());
        for (Path path : foreign) {
            assertEquals("another SDK", Files.readString(path));
        }
        assertEquals(List.of(), reported);
        assertEquals(2, files().size(), "a clean spool was not retired");
        for (String pattern : List.of("*.spool.sqlite3", "*.gospool.sqlite3", "*.db")) {
            PathMatcher other = FileSystems.getDefault().getPathMatcher("glob:" + pattern);
            assertFalse(other.matches(Path.of("x" + SpoolStore.SUFFIX)), "other SDKs would adopt this file");
        }
    }

    @Test
    void concurrentAppendsAreGapFree() throws Exception {
        Spool spool = open();
        ExecutorService threads = Executors.newFixedThreadPool(16);
        try {
            List<Future<?>> done = new ArrayList<>();
            for (int i = 0; i < 50; i++) {
                done.add(threads.submit(() -> {
                    String id = Uuid7.next();
                    spool.track(id);
                    spool.append(intent(id));
                    spool.append(settled(id));
                    return null;
                }));
            }
            for (Future<?> task : done) {
                task.get();
            }
        } finally {
            threads.shutdown();
        }
        flush(spool); // the server checks the sequence numbers
        assertEquals(100, server.facts().size());
    }

    @Test
    void anAnsweredAdmissionEndsALongBackoffEarly() throws Exception {
        server.refuseFacts(true);
        Spool spool = open();
        spool.append(intent("a"));
        // After six failures the next wait is 8 to 16 seconds.
        long deadline = System.nanoTime() + Duration.ofSeconds(30).toNanos();
        while (server.ingests() < 6 && System.nanoTime() < deadline) {
            Thread.sleep(10);
        }
        server.refuseFacts(false);
        long failed = System.nanoTime();
        while (server.facts().isEmpty()) {
            assertTrue(System.nanoTime() - failed < Duration.ofSeconds(17).toNanos(), "no retry");
            spool.serverAnswered();
            Thread.sleep(10);
        }
        long waited = Duration.ofNanos(System.nanoTime() - failed).toMillis();
        assertTrue(waited >= 4_500 && waited < 7_000, "waited " + waited + " ms");
    }

    @Test
    void networkMountsAreReported() {
        List<String> mounts = List.of(
                "22 1 0:20 / / rw,relatime - ext4 /dev/vda1 rw",
                "36 22 0:42 / /data rw - nfs4 server:/export rw",
                "37 36 0:43 / /data/local rw - xfs /dev/vdb1 rw");
        assertNull(Spool.NetworkMounts.warning(Path.of("/var/lib/app"), mounts));
        assertNotNull(Spool.NetworkMounts.warning(Path.of("/data/app"), mounts));
        assertNull(Spool.NetworkMounts.warning(Path.of("/data/local/app"), mounts));
    }
}
