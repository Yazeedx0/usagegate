package io.github.yazeedx0.usagegate.examples;

import com.sun.net.httpserver.HttpServer;
import io.github.yazeedx0.usagegate.Bound;
import io.github.yazeedx0.usagegate.Failure;
import io.github.yazeedx0.usagegate.Outcome;
import io.github.yazeedx0.usagegate.ProviderException;
import io.github.yazeedx0.usagegate.Reservation;
import io.github.yazeedx0.usagegate.ReserveOptions;
import io.github.yazeedx0.usagegate.RetryProfile;
import io.github.yazeedx0.usagegate.Settlement;
import io.github.yazeedx0.usagegate.UsageGate;
import io.github.yazeedx0.usagegate.UsageGateConfig;
import io.github.yazeedx0.usagegate.money.Money;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import io.github.yazeedx0.usagegate.usage.UsageStatus;
import java.io.IOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.time.Duration;
import java.util.List;
import java.util.Map;

/**
 * Budgets a call that the guard does not know, with a bound chosen by the caller. It needs
 * USAGEGATE_URL and USAGEGATE_API_KEY. The "provider" runs in this process and answers with two
 * numbers: the input and the output tokens.
 */
public final class CustomProvider {
    private CustomProvider() {}

    public static void main(String[] arguments) throws IOException, InterruptedException {
        UsageGateConfig config = UsageGateConfig.builder(
                        System.getenv().getOrDefault("USAGEGATE_URL", ""),
                        System.getenv().getOrDefault("USAGEGATE_API_KEY", ""),
                        Path.of("usagegate-spool")) // use a persistent directory in production
                .build();
        HttpServer provider = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
        provider.createContext("/", exchange -> {
            byte[] answer = "12 5".getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(200, answer.length);
            exchange.getResponseBody().write(answer);
            exchange.close();
        });
        provider.start();
        try (UsageGate usageGate = UsageGate.open(config)) {
            URI uri = URI.create("http://127.0.0.1:" + provider.getAddress().getPort() + "/generate");
            System.out.println("settled: " + call(usageGate, uri));
        } finally {
            provider.stop(0);
        }
    }

    static Outcome call(UsageGate usageGate, URI uri) throws IOException, InterruptedException {
        HttpClient http = HttpClient.newHttpClient();
        HttpRequest request =
                HttpRequest.newBuilder(uri).timeout(Duration.ofSeconds(30)).build();
        // The most that one attempt can cost. Provider, API and model name the prices that the
        // server settles with.
        Bound bound = Bound.manual(Money.fromUsd("0.01"), Usage.OPENAI, Usage.CHAT_COMPLETIONS, "gpt-4o-mini");
        try (Reservation reservation = usageGate.reserve(bound, ReserveOptions.tags(Map.of("team", "search")))) {
            HttpResponse<String> response = reservation.run(RetryProfile.OPENAI, 2, attempt -> {
                HttpResponse<String> answer = http.send(request, HttpResponse.BodyHandlers.ofString());
                if (answer.statusCode() != 200) {
                    throw new ProviderException(
                            Failure.response(answer.statusCode(), answer.headers(), "http_error", null), null);
                }
                return answer;
            });
            // Usage.fromResponse reads the answers of the known APIs. This one needs its own quantities.
            String[] tokens = response.body().split(" ", 2);
            UsageRecord usage = new UsageRecord(
                    Usage.OPENAI,
                    Usage.CHAT_COMPLETIONS,
                    "gpt-4o-mini",
                    UsageStatus.COMPLETE,
                    Map.of("input.text", Long.parseLong(tokens[0]), "output.text", Long.parseLong(tokens[1])),
                    Map.of(),
                    List.of(),
                    Map.of("service_tier", "default"),
                    "response",
                    List.of());
            return reservation.settle(Settlement.of(usage));
        }
    }
}
