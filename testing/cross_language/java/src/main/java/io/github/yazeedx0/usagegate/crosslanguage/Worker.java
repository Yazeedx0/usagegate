package io.github.yazeedx0.usagegate.crosslanguage;

import com.anthropic.client.AnthropicClient;
import com.anthropic.client.okhttp.AnthropicOkHttpClient;
import com.anthropic.core.http.StreamResponse;
import com.anthropic.errors.AnthropicIoException;
import com.anthropic.models.messages.MessageCreateParams;
import com.anthropic.models.messages.RawMessageStreamEvent;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import io.github.yazeedx0.usagegate.Bound;
import io.github.yazeedx0.usagegate.BudgetExceededException;
import io.github.yazeedx0.usagegate.Guard;
import io.github.yazeedx0.usagegate.Reservation;
import io.github.yazeedx0.usagegate.ReserveOptions;
import io.github.yazeedx0.usagegate.RetryProfile;
import io.github.yazeedx0.usagegate.Settlement;
import io.github.yazeedx0.usagegate.UsageGate;
import io.github.yazeedx0.usagegate.UsageGateConfig;
import io.github.yazeedx0.usagegate.anthropic.UsageGateAnthropic;
import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import io.github.yazeedx0.usagegate.pricing.Quote;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import org.jspecify.annotations.Nullable;

/** Runs one scenario against a real UsageGate server and prints JSON lines. */
public final class Worker {
    private final Map<String, @Nullable Object> arguments;
    private final BufferedReader commands;

    private Worker(BufferedReader commands) throws IOException {
        this.commands = commands;
        // Not on the command line: Linux limits one argument to 128 KiB.
        arguments = Json.parseObject(Objects.requireNonNull(commands.readLine(), "no arguments"));
    }

    public static void main(String[] arguments) throws Exception {
        // The threads of the proxy must not keep a failed worker alive.
        Thread.setDefaultUncaughtExceptionHandler((thread, problem) -> {
            problem.printStackTrace();
            Runtime.getRuntime().halt(1);
        });
        new Worker(new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8))).run();
    }

    private String text(String name) {
        Object value = Objects.requireNonNull(arguments.get(name), name);
        return value instanceof JsonNumber number ? number.text() : value.toString();
    }

    private void run() throws Exception {
        String mode = text("mode");
        String server = mode.equals("crash") ? withoutIngest(text("server_url")) : text("server_url");
        Map<String, String> tags = new HashMap<>();
        Map<String, @Nullable Object> given = Json.object(arguments.get("tags"));
        if (given != null) {
            given.forEach((name, value) -> tags.put(name, String.valueOf(value)));
        }
        UsageGate usageGate =
                UsageGate.open(UsageGateConfig.builder(server, text("api_key"), Path.of(text("spool_dir")))
                        .tags(tags)
                        .admissionTimeout(Duration.ofSeconds(Long.parseLong(text("timeout_seconds"))))
                        .onError(problem -> System.err.println(problem))
                        .build());
        switch (mode) {
            case "burst" -> burst(usageGate);
            case "crash" -> crash(usageGate);
            case "stream" -> stream(usageGate);
            case "extend" -> {
                try (Reservation reservation = usageGate.reserve(bound())) {
                    reservation.extend(Duration.ofHours(1));
                    emit(Map.of("id", reservation.id()));
                }
            }
            case "quote" -> quote(usageGate);
            case "recover" -> {} // opening the client adopts what crashed processes left
            default -> throw new IllegalArgumentException(mode);
        }
        if (!usageGate.flush(Duration.ofSeconds(30)) || !usageGate.close(Duration.ofSeconds(30))) {
            throw new IllegalStateException("facts were not shipped");
        }
        emit(Map.of("closed", true));
    }

    private static void emit(Object value) {
        System.out.println(Json.compact(value));
    }

    private Bound bound() {
        return Bound.manual(Long.parseLong(text("nano")), Usage.OPENAI, Usage.CHAT_COMPLETIONS, "gpt-4o-mini");
    }

    private void expect(String command) throws IOException {
        String line = commands.readLine();
        if (!command.equals(line)) {
            throw new IllegalStateException("expected " + command + ", got " + line);
        }
    }

    /** Requests many reservations at once, reports them, and releases them on command. */
    private void burst(UsageGate usageGate) throws Exception {
        emit(Map.of("waiting", true));
        expect("start");
        List<Reservation> admitted = new ArrayList<>();
        Map<String, Long> denied = new HashMap<>();
        List<String> errors = new ArrayList<>();
        ExecutorService threads = Executors.newFixedThreadPool(128);
        List<Future<Reservation>> calls = new ArrayList<>();
        for (int i = 0; i < Integer.parseInt(text("count")); i++) {
            ReserveOptions tags = ReserveOptions.tags(Map.of("worker", "java", "index", Integer.toString(i)));
            ReserveOptions options = arguments.get("customer") == null ? tags : tags.withCustomer(text("customer"));
            calls.add(threads.submit(() -> usageGate.reserve(bound(), options)));
        }
        for (Future<Reservation> call : calls) {
            try {
                admitted.add(call.get());
            } catch (ExecutionException e) {
                if (e.getCause() instanceof BudgetExceededException exceeded) {
                    denied.merge(String.valueOf(exceeded.reason()), 1L, Long::sum);
                } else {
                    errors.add(String.valueOf(e.getCause()));
                }
            }
        }
        threads.shutdown();
        emit(Map.of("ids", admitted.stream().map(Reservation::id).toList(), "denied", denied, "errors", errors));
        expect("release");
        admitted.forEach(Reservation::close);
    }

    /** Leaves one reservation in each state, with every fact only in the spool, and waits to be killed. */
    private void crash(UsageGate usageGate) throws Exception {
        Reservation admitted = usageGate.reserve(bound());
        Reservation dispatched = usageGate.reserve(bound());
        dispatched.begin();
        Reservation settled = usageGate.reserve(bound());
        settled.run(RetryProfile.NONE, 0, attempt -> "ok");
        byte[] answer = ("{\"model\":\"gpt-4o-mini\",\"service_tier\":\"default\",\"choices\":[],\"usage\":"
                        + "{\"prompt_tokens\":400,\"completion_tokens\":200,\"total_tokens\":600}}")
                .getBytes(StandardCharsets.UTF_8);
        settled.settle(Settlement.of(Usage.fromResponse(Usage.OPENAI, Usage.CHAT_COMPLETIONS, answer)));
        emit(Map.of("admitted", admitted.id(), "dispatched", dispatched.id(), "settled", settled.id()));
        Thread.sleep(Long.MAX_VALUE);
    }

    /** Starts a proxy that passes admissions on but no facts, like a partial network failure. */
    private static String withoutIngest(String target) throws IOException {
        HttpClient http = HttpClient.newHttpClient();
        HttpServer proxy = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
        proxy.createContext("/", exchange -> {
            if (exchange.getRequestURI().getPath().endsWith("/v1/ingest")) {
                exchange.sendResponseHeaders(503, -1);
                exchange.close();
            } else {
                forward(http, target, exchange);
            }
        });
        proxy.start();
        return "http://127.0.0.1:" + proxy.getAddress().getPort();
    }

    private static void forward(HttpClient http, String target, HttpExchange exchange) throws IOException {
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(target + exchange.getRequestURI()))
                .POST(HttpRequest.BodyPublishers.ofByteArray(
                        exchange.getRequestBody().readAllBytes()));
        for (String name : List.of("Authorization", "Content-Type", "Content-Encoding")) {
            String value = exchange.getRequestHeaders().getFirst(name);
            if (value != null) {
                request.header(name, value);
            }
        }
        try {
            HttpResponse<byte[]> response = http.send(request.build(), HttpResponse.BodyHandlers.ofByteArray());
            response.headers()
                    .firstValue("UsageGate-Contracts")
                    .ifPresent(contracts -> exchange.getResponseHeaders().set("UsageGate-Contracts", contracts));
            exchange.sendResponseHeaders(response.statusCode(), response.body().length);
            exchange.getResponseBody().write(response.body());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            exchange.close();
        }
    }

    /**
     * Makes one streamed call with the official Anthropic SDK. The server computes the bound, unless
     * the scenario states one.
     */
    private void stream(UsageGate usageGate) {
        URI provider = URI.create(text("provider_url"));
        Map<String, Object> result = new HashMap<>();
        Guard guard = usageGate
                .guard()
                .withHost(provider.getAuthority(), Usage.ANTHROPIC)
                .withOnSettled(settled -> {
                    result.put("outcome", settled.outcome().wire());
                    result.put("id", settled.reservationId());
                });
        if (Boolean.TRUE.equals(arguments.get("stated"))) {
            guard = guard.withBound(Bound.manual(
                    Long.parseLong(text("nano")), Usage.ANTHROPIC, Usage.MESSAGES, "claude-3-5-haiku-latest"));
        }
        if (Boolean.TRUE.equals(arguments.get("strict"))) {
            guard = guard.withStrict();
        }
        AnthropicClient original = AnthropicOkHttpClient.builder()
                .apiKey("fake")
                .baseUrl(provider.toString())
                .build();
        StringBuilder text = new StringBuilder();
        result.put("failed", false);
        try (StreamResponse<RawMessageStreamEvent> events = UsageGateAnthropic.wrap(original, guard)
                .messages()
                .createStreaming(MessageCreateParams.builder()
                        .model("claude-3-5-haiku-latest")
                        .maxTokens(64)
                        .addUserMessage("hello")
                        .build())) {
            events.stream()
                    .flatMap(event -> event.contentBlockDelta().stream())
                    .flatMap(event -> event.delta().text().stream())
                    .forEach(delta -> text.append(delta.text()));
        } catch (AnthropicIoException e) {
            result.put("failed", true);
        } catch (UnboundedRequestException e) {
            result.put("refused", e.reasons());
        }
        original.close();
        result.put("text", text.toString());
        emit(result);
    }

    private void quote(UsageGate usageGate) {
        List<Map<String, Object>> quotes = new ArrayList<>();
        for (Object entry : Objects.requireNonNull(Json.list(arguments.get("requests")))) {
            Map<String, @Nullable Object> request = Objects.requireNonNull(Json.object(entry));
            byte[] body = Json.compact(request.get("body")).getBytes(StandardCharsets.UTF_8);
            try {
                Quote quote = usageGate.quote(
                        String.valueOf(request.get("provider")), String.valueOf(request.get("api")), body);
                quotes.add(Map.of(
                        "hold_nano", Long.toString(quote.holdNano()),
                        "quality", quote.quality().wire(),
                        "model", quote.model(),
                        "input_tokens", quote.inputTokens(),
                        "output_tokens", quote.outputTokens(),
                        "reasons", quote.reasons()));
            } catch (UnboundedRequestException e) {
                quotes.add(Map.of("refused", e.reasons()));
            }
        }
        emit(quotes);
    }
}
