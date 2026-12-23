package io.github.yazeedx0.usagegate.internal;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpResponse.BodySubscribers;
import java.time.Duration;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import org.jspecify.annotations.Nullable;

/** Sends authenticated POST requests to the UsageGate server. */
public final class ServerConnection {
    private static final int MAX_CONCURRENT = 64;

    private final HttpClient client;
    private final String baseUrl;
    private final String apiKey;
    private final Semaphore slots = new Semaphore(MAX_CONCURRENT);

    public ServerConnection(HttpClient client, String baseUrl, String apiKey) {
        this.client = client;
        this.baseUrl = baseUrl;
        this.apiKey = apiKey;
    }

    @SuppressWarnings("ArrayRecordComponent") // replies are never compared
    public record Reply(int status, @Nullable String retryAfter, String contracts, byte[] body) {
        /** Returns a Retry-After of whole seconds, or -1. Servers may also send a date. */
        public long retryAfterSeconds() {
            return retryAfter != null && retryAfter.matches("[0-9]{1,9}") ? Long.parseLong(retryAfter) : -1;
        }

        /**
         * Returns the newest version of a contract that the server reads, or 0. It reads the older
         * ones too.
         */
        public int reads(String contract) {
            for (String item : contracts.split(",", -1)) {
                String[] parts = item.strip().split("=", 2);
                if (parts.length == 2 && parts[0].equals(contract) && parts[1].matches("[0-9]{1,9}")) {
                    return Integer.parseInt(parts[1]);
                }
            }
            return 0;
        }
    }

    /**
     * Sends one request and reads the whole answer.
     *
     * @param timeout covers everything, including the answer's body
     * @param maxBytes an answer beyond this size is cut off
     */
    public Reply post(String path, byte[] body, boolean gzip, Duration timeout, int maxBytes)
            throws IOException, InterruptedException {
        long deadline = System.nanoTime() + timeout.toNanos();
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(baseUrl + path))
                .header("Authorization", "Bearer " + apiKey)
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofByteArray(body));
        if (gzip) {
            request.header("Content-Encoding", "gzip");
        }
        if (!slots.tryAcquire(timeout.toNanos(), TimeUnit.NANOSECONDS)) {
            throw new IOException("too many concurrent requests to the UsageGate server");
        }
        CompletableFuture<HttpResponse<byte[]>> exchange = null;
        try {
            exchange = client.sendAsync(request.build(), info -> limited(maxBytes));
            HttpResponse<byte[]> response =
                    exchange.get(Math.max(0, deadline - System.nanoTime()), TimeUnit.NANOSECONDS);
            return new Reply(
                    response.statusCode(),
                    response.headers().firstValue("Retry-After").orElse(null),
                    String.join(",", response.headers().allValues("UsageGate-Contracts")),
                    response.body());
        } catch (ExecutionException e) {
            Throwable cause = e.getCause() == null ? e : e.getCause();
            throw new IOException("the UsageGate server is not reachable: " + cause, cause);
        } catch (TimeoutException e) {
            throw new IOException("the UsageGate server did not answer within " + timeout, e);
        } finally {
            if (exchange != null) {
                exchange.cancel(true); // no effect on a completed exchange
            }
            slots.release();
        }
    }

    private static HttpResponse.BodySubscriber<byte[]> limited(int maxBytes) {
        ByteArrayOutputStream content = new ByteArrayOutputStream();
        return BodySubscribers.mapping(
                BodySubscribers.ofByteArrayConsumer(part -> part.ifPresent(
                        bytes -> content.write(bytes, 0, Math.min(bytes.length, maxBytes - content.size())))),
                done -> content.toByteArray());
    }
}
