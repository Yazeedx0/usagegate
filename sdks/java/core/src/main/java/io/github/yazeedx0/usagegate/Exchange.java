package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonException;
import io.github.yazeedx0.usagegate.internal.Texts;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageReport;
import java.io.IOException;
import java.net.http.HttpHeaders;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.function.Consumer;
import org.jspecify.annotations.Nullable;

/** One guarded logical call. It owns the reservation and closes it. */
final class Exchange {
    private static final int MAX_ERROR_BODY = 1 << 20;

    private final UsageGate client;
    private final Reservation reservation;
    private final String provider;
    private final String api;
    private final RetryProfile profile;
    private final int maxRetries;
    private final Consumer<Settled> onSettled;

    Exchange(
            UsageGate client,
            Reservation reservation,
            String provider,
            String api,
            int maxRetries,
            Consumer<Settled> onSettled) {
        this.client = client;
        this.reservation = reservation;
        this.provider = provider;
        this.api = api;
        this.profile = provider.equals(Usage.OPENAI) ? RetryProfile.OPENAI : RetryProfile.ANTHROPIC;
        this.maxRetries = maxRetries;
        this.onSettled = onSettled;
    }

    ProviderResponse run(ProviderRequest request, byte[] body, Guard.Transport next) throws IOException {
        boolean streaming = false; // then the reservation belongs to the response body
        try {
            for (int retries = 0; ; retries++) {
                Attempt attempt = reservation.begin();
                ProviderResponse response;
                try {
                    response = next.send(attemptRequest(request, body, retries));
                } catch (IOException | RuntimeException e) {
                    if (retry(attempt, Failure.of(e), retries, null)) {
                        continue;
                    }
                    throw e;
                }
                if (response.status() >= 300) {
                    ReplayBody content = ReplayBody.read(response.body(), MAX_ERROR_BODY);
                    if (retry(attempt, rejection(response, content.content()), retries, response)) {
                        continue;
                    }
                    return new ProviderResponse(response.status(), response.headers(), content);
                }
                if (response.isEventStream()) {
                    attempt.succeed();
                    streaming = true;
                    return new ProviderResponse(response.status(), response.headers(), stream(response));
                }
                ReplayBody content = ReplayBody.read(response.body(), Integer.MAX_VALUE);
                ProviderResponse answer = new ProviderResponse(response.status(), response.headers(), content);
                IOException problem = content.problem();
                if (problem != null && profile.retriesDroppedBody() && mayRetry(retries)) {
                    if (retry(attempt, broken(response, problem), retries, response)) {
                        continue;
                    }
                    return answer;
                }
                attempt.succeed();
                settle(response, problem == null ? usage(response, content.content()) : null);
                return answer;
            }
        } finally {
            if (!streaming) {
                close();
            }
        }
    }

    private boolean mayRetry(int retriesTaken) {
        return retriesTaken < maxRetries && !Thread.currentThread().isInterrupted();
    }

    /**
     * Records a failed attempt. If it should be repeated, closes its response, waits and returns
     * true.
     */
    private boolean retry(Attempt attempt, Failure failure, int retriesTaken, @Nullable ProviderResponse response) {
        try {
            reservation.fail(attempt, failure);
        } catch (SpoolUnavailableException e) {
            client.report(e);
            return false;
        }
        if (!mayRetry(retriesTaken) || !profile.shouldRetry(failure)) {
            return false;
        }
        if (response != null) {
            try {
                response.close();
            } catch (IOException e) {
                // The connection is lost, but nothing else is.
            }
        }
        reservation.pause(profile, retriesTaken, failure);
        return true;
    }

    private static ProviderRequest attemptRequest(ProviderRequest request, byte[] body, int retriesTaken) {
        Map<String, List<String>> headers = new TreeMap<>(String.CASE_INSENSITIVE_ORDER);
        headers.putAll(request.headers().map());
        headers.replace("Content-Length", List.of(Integer.toString(body.length)));
        headers.replace("X-Stainless-Retry-Count", List.of(Integer.toString(retriesTaken)));
        return new ProviderRequest(
                request.method(), request.uri(), HttpHeaders.of(headers, (name, value) -> true), body);
    }

    /** Compressed content counts as unreadable: it is passed through as it came. */
    private UsageReport usage(ProviderResponse response, byte[] content) {
        return Usage.fromResponse(provider, api, response.encoding().isEmpty() ? content : new byte[0]);
    }

    private StreamBody stream(ProviderResponse response) {
        return new StreamBody(
                response.body(),
                Usage.stream(provider, api),
                response.encoding().isEmpty(),
                usage -> settle(response, usage));
    }

    /**
     * Records the result. The provider was paid and answered, so a spool failure must not withhold
     * the answer: it is reported, and the durable intent keeps the cost uncertain.
     */
    private void settle(ProviderResponse response, @Nullable UsageReport usage) {
        if (usage != null && usage.counters() == null && usage.unreadable() > 0) {
            client.report(new UsageGateException("usage of reservation " + reservation.id()
                    + " is unknown: the answer could not be read"
                    + (response.encoding().isEmpty() ? "" : " (" + response.encoding() + "-encoded)")));
        }
        Outcome outcome = Outcome.UNCERTAIN;
        try {
            outcome = reservation.settle(new Settlement(usage, response.status(), response.requestId()));
        } catch (SpoolUnavailableException e) {
            client.report(e);
        }
        try {
            onSettled.accept(new Settled(reservation.id(), outcome, usage));
        } catch (RuntimeException e) {
            client.report(e);
        }
    }

    private void close() {
        try {
            reservation.close();
        } catch (SpoolUnavailableException e) {
            client.report(e);
        }
    }

    private static Failure broken(ProviderResponse response, IOException problem) {
        Failure failure = Failure.of(problem);
        return new Failure(0, response.headers(), true, false, failure.type(), response.requestId());
    }

    private static Failure rejection(ProviderResponse response, byte[] content) {
        String type = "http_" + response.status();
        try {
            Map<String, @Nullable Object> error =
                    Json.object(Json.parseObject(content).get("error"));
            if (error != null) {
                for (String name : List.of("type", "code", "status")) {
                    // Anything longer than an identifier could quote the request.
                    if (error.get(name) instanceof String text && Texts.isToken(text)) {
                        type = text;
                        break;
                    }
                }
            }
        } catch (JsonException e) {
            // Not the provider's own error document; the status says enough.
        }
        return Failure.response(response.status(), response.headers(), type, response.requestId());
    }
}
