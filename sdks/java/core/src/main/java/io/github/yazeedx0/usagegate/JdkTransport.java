package io.github.yazeedx0.usagegate;

import java.io.IOException;
import java.io.InputStream;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Locale;
import java.util.Set;

/** Sends guarded requests with the HTTP client of the JDK, for providers without an SDK module. */
public final class JdkTransport implements Guard.Transport {
    /** Headers that {@link HttpClient} sets itself and does not accept. */
    private static final Set<String> RESTRICTED = Set.of("connection", "content-length", "expect", "host", "upgrade");

    private final HttpClient client;
    private final Duration timeout;

    /**
     * Creates a transport.
     *
     * @param client must not follow redirects, because it would resend the request body unseen
     * @param timeout how long to wait for the response headers of one attempt
     */
    public JdkTransport(HttpClient client, Duration timeout) {
        if (client.followRedirects() != HttpClient.Redirect.NEVER) {
            throw new IllegalArgumentException("the HTTP client of a guarded transport must not follow redirects");
        }
        this.client = client;
        this.timeout = timeout;
    }

    @Override
    public ProviderResponse send(ProviderRequest request) throws IOException {
        HttpRequest.Builder builder = HttpRequest.newBuilder(request.uri())
                .timeout(timeout)
                .method(request.method(), HttpRequest.BodyPublishers.ofByteArray(request.body()));
        request.headers().map().forEach((name, values) -> {
            if (!RESTRICTED.contains(name.toLowerCase(Locale.ROOT))) {
                values.forEach(value -> builder.header(name, value));
            }
        });
        try {
            HttpResponse<InputStream> response =
                    client.send(builder.build(), HttpResponse.BodyHandlers.ofInputStream());
            return new ProviderResponse(response.statusCode(), response.headers(), response.body());
        } catch (InterruptedException e) {
            throw CallInterruptedException.restoring(e);
        }
    }
}
