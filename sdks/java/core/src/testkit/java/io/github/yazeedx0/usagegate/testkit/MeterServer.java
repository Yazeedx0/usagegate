package io.github.yazeedx0.usagegate.testkit;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import io.github.yazeedx0.usagegate.internal.Uuid7;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.zip.GZIPInputStream;
import org.jspecify.annotations.Nullable;

/**
 * A minimal in-memory UsageGate server: it admits everything unless told otherwise, and records
 * what it receives. The tests in testing/cross_language/java use the real one.
 */
public final class MeterServer implements AutoCloseable {
    public static final String API_KEY = "test-key";
    /** The bound that the server computes for every measured request, unless told otherwise. */
    public static final long BOUND_NANO = 5000;

    private final HttpServer http;
    private final ExecutorService threads = Executors.newCachedThreadPool();

    private final List<Map<String, @Nullable Object>> admissions = new ArrayList<>();
    private final List<String> calls = new ArrayList<>();
    private final Map<String, Long> holds = new HashMap<>();
    private final List<Map<String, @Nullable Object>> facts = new ArrayList<>();
    private final Map<String, Long> highest = new HashMap<>();
    private final List<String> problems = new ArrayList<>();
    private boolean deny;
    private int status;
    private boolean down;
    private int ingests;
    private Duration lease = Duration.ofMinutes(10);
    private String contracts = "measurement=1, report=1";
    private long bound = BOUND_NANO;
    private String quality = "provisional";
    private List<String> unbounded = List.of();
    private final List<String> received = new ArrayList<>();

    public MeterServer() {
        try {
            http = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
        http.setExecutor(threads);
        http.createContext("/v1/admissions", this::admission);
        http.createContext("/v1/quotes", this::quote);
        http.createContext("/v1/ingest", this::ingest);
        http.start();
    }

    public String url() {
        return "http://127.0.0.1:" + http.getAddress().getPort();
    }

    @Override
    public void close() {
        http.stop(0);
        threads.shutdownNow();
    }

    /** Refuses all admissions. */
    public synchronized void deny(boolean refuse) {
        deny = refuse;
    }

    /** Answers admission calls with this status; 0 restores normal answers. */
    public synchronized void failAdmissions(int httpStatus) {
        status = httpStatus;
    }

    /** Refuses facts. */
    public synchronized void refuseFacts(boolean refuse) {
        down = refuse;
    }

    public synchronized void lease(Duration duration) {
        lease = duration;
    }

    /** Behaves like a server from before measured admissions. */
    public synchronized void old() {
        contracts = "";
    }

    /** Computes this bound and quality for every measured request. */
    public synchronized void bound(long nano, String boundQuality) {
        bound = nano;
        quality = boundQuality;
    }

    /** Refuses measured requests, because they have no bound. */
    public synchronized void refuseUnbounded(String... reasons) {
        unbounded = List.of(reasons);
    }

    /** Reads an admission or a quote. Returns null if it was answered already. */
    private @Nullable Map<String, @Nullable Object> decide(HttpExchange exchange) throws IOException {
        byte[] content = exchange.getRequestBody().readAllBytes();
        String path = exchange.getRequestURI().getPath();
        calls.add(path);
        received.add(new String(content, StandardCharsets.UTF_8));
        if (!("Bearer " + API_KEY).equals(exchange.getRequestHeaders().getFirst("Authorization"))) {
            problems.add("bad admission key");
        }
        if (status != 0) {
            answer(exchange, status, Map.of());
            return null;
        }
        Map<String, @Nullable Object> body = Json.parseObject(content);
        boolean isQuote = path.equals("/v1/quotes");
        if (isQuote || body.containsKey("measurements")) {
            if (contracts.isEmpty()) {
                refuse(exchange, isQuote ? 404 : 422, "invalid_request", List.of());
                return null;
            }
            boolean strict = Boolean.TRUE.equals(body.get("require_verified")) && !quality.equals("verified");
            if (strict || !unbounded.isEmpty()) {
                refuse(exchange, 422, "unbounded_request", strict ? List.of("not verified") : unbounded);
                return null;
            }
        }
        return body;
    }

    private void refuse(HttpExchange exchange, int httpStatus, String code, List<String> reasons) throws IOException {
        answer(
                exchange,
                httpStatus,
                Map.of("error", Map.of("code", code, "message", "refused by the test", "reasons", reasons)));
    }

    private synchronized void quote(HttpExchange exchange) throws IOException {
        Map<String, @Nullable Object> body = decide(exchange);
        if (body == null) {
            return;
        }
        answer(
                exchange,
                200,
                Map.of(
                        "bound_nano",
                        bound,
                        "bound_quality",
                        quality,
                        "reasons",
                        List.of("prices are not verified"),
                        "rates",
                        List.of(),
                        "model",
                        body.get("model") + "-resolved",
                        "input_tokens",
                        11,
                        "output_tokens",
                        7));
    }

    private synchronized void admission(HttpExchange exchange) throws IOException {
        String path = exchange.getRequestURI().getPath();
        Map<String, @Nullable Object> body = decide(exchange);
        if (body == null) {
            return;
        }
        boolean measured = body.containsKey("measurements");
        String id;
        long hold;
        if (path.equals("/v1/admissions")) {
            admissions.add(body);
            id = String.valueOf(body.get("reservation_id"));
            hold = measured ? bound : number(body.get("bound_nano"));
            if (!deny) {
                holds.put(id, hold);
            }
        } else {
            id = path.split("/", -1)[3];
            if (body.containsKey("amount_nano") && !deny) {
                holds.merge(id, number(body.get("amount_nano")), Long::sum);
            }
            hold = holds.getOrDefault(id, 0L);
        }
        Map<String, @Nullable Object> reply = new HashMap<>();
        reply.put("reservation_id", id);
        reply.put("decision", deny ? "denied" : "admitted");
        reply.put("state", deny ? "DENIED" : "HELD");
        reply.put("hold_nano", hold);
        reply.put("deadline", Instant.now().plus(lease).toString());
        reply.put("denied_node", deny ? Uuid7.next() : null);
        reply.put("denied_reason", deny ? "insufficient_headroom" : null);
        reply.put("replay", false);
        if (!contracts.isEmpty() && path.equals("/v1/admissions")) {
            reply.put("bound_nano", hold);
            reply.put("bound_quality", measured ? quality : body.get("bound_quality"));
            reply.put("reasons", List.of());
            reply.put("rates", null);
        }
        answer(exchange, 200, reply);
    }

    private synchronized void ingest(HttpExchange exchange) throws IOException {
        byte[] content = exchange.getRequestBody().readAllBytes();
        ingests++;
        if (down) {
            answer(exchange, 503, Map.of());
            return;
        }
        List<@Nullable Object> batch;
        try (InputStream gzip = new GZIPInputStream(new ByteArrayInputStream(content))) {
            byte[] facts = gzip.readAllBytes();
            received.add(new String(facts, StandardCharsets.UTF_8));
            batch = Json.list(Json.parse(facts));
        }
        String instance = "";
        long last = 0;
        for (Object item : batch == null ? List.of() : batch) {
            Map<String, @Nullable Object> fact = Json.object(item);
            if (fact == null) {
                problems.add("a fact is not an object");
                continue;
            }
            instance = String.valueOf(fact.get("instance_id"));
            last = number(fact.get("local_seq"));
            long seen = highest.getOrDefault(instance, 0L);
            if (last > seen) {
                if (last != seen + 1) {
                    problems.add("gap before fact " + last + " of " + instance);
                }
                highest.put(instance, last);
                facts.add(fact);
            }
        }
        answer(exchange, 200, Map.of("instance_id", instance, "local_seq", last));
    }

    private void answer(HttpExchange exchange, int httpStatus, Map<String, @Nullable Object> body) throws IOException {
        byte[] content = Json.canonical(body).getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json");
        if (!contracts.isEmpty()) {
            exchange.getResponseHeaders().set("UsageGate-Contracts", contracts);
        }
        exchange.sendResponseHeaders(httpStatus, content.length);
        exchange.getResponseBody().write(content);
        exchange.close();
    }

    public static long number(@Nullable Object value) {
        return value instanceof JsonNumber number ? number.toLong().orElseThrow() : -1;
    }

    /** Returns the paths of all admission calls. */
    public synchronized List<String> calls() {
        return List.copyOf(calls);
    }

    /** Returns every request body as it arrived, those with facts decompressed. */
    public synchronized List<String> received() {
        return List.copyOf(received);
    }

    public synchronized Map<String, @Nullable Object> admission(int index) {
        return admissions.get(index);
    }

    public synchronized long held(String reservationId) {
        return holds.getOrDefault(reservationId, 0L);
    }

    public synchronized int ingests() {
        return ingests;
    }

    /** Returns every protocol violation that the server saw. */
    public synchronized List<String> problems() {
        return List.copyOf(problems);
    }

    public synchronized List<Map<String, @Nullable Object>> facts() {
        return List.copyOf(facts);
    }

    public List<Map<String, @Nullable Object>> facts(String kind) {
        return facts().stream().filter(fact -> kind.equals(fact.get("kind"))).toList();
    }

    public List<String> kinds() {
        return facts().stream().map(fact -> String.valueOf(fact.get("kind"))).toList();
    }

    /** Returns one field of all facts of a kind. */
    public List<String> field(String kind, String name) {
        return facts(kind).stream().map(fact -> String.valueOf(fact.get(name))).toList();
    }
}
