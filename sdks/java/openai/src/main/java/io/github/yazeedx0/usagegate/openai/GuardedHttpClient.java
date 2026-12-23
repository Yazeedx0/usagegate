package io.github.yazeedx0.usagegate.openai;

import com.openai.core.RequestOptions;
import com.openai.core.http.Headers;
import com.openai.core.http.HttpClient;
import com.openai.core.http.HttpRequest;
import com.openai.core.http.HttpRequestBody;
import com.openai.core.http.HttpResponse;
import com.openai.errors.OpenAIIoException;
import com.openai.errors.OpenAIRetryableException;
import io.github.yazeedx0.usagegate.CallInterruptedException;
import io.github.yazeedx0.usagegate.Failure;
import io.github.yazeedx0.usagegate.Guard;
import io.github.yazeedx0.usagegate.ProviderException;
import io.github.yazeedx0.usagegate.ProviderRequest;
import io.github.yazeedx0.usagegate.ProviderResponse;
import io.github.yazeedx0.usagegate.UnguardedRequestException;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.UncheckedIOException;
import java.net.URI;
import java.net.http.HttpHeaders;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import org.jspecify.annotations.Nullable;

/** Sends the requests of the SDK through a guard. */
final class GuardedHttpClient implements HttpClient {
    private static final HttpHeaders NO_HEADERS = HttpHeaders.of(Map.of(), (name, value) -> true);

    private final HttpClient next;
    private final Guard guard;

    GuardedHttpClient(HttpClient next, Guard guard) {
        this.next = next;
        this.guard = guard;
    }

    /** Sends one attempt, without retries. */
    private interface Attempts {
        HttpResponse send(HttpRequest attempt);
    }

    @Override
    public HttpResponse execute(HttpRequest request, RequestOptions options) {
        return covers(request)
                ? send(request, attempt -> next.execute(attempt, options))
                : next.execute(request, options);
    }

    @Override
    public CompletableFuture<HttpResponse> executeAsync(HttpRequest request, RequestOptions options) {
        try {
            return covers(request)
                    ? guard.async(() -> send(request, attempt -> await(next.executeAsync(attempt, options))))
                    : next.executeAsync(request, options);
        } catch (UnguardedRequestException refused) {
            return CompletableFuture.failedFuture(refused);
        }
    }

    private boolean covers(HttpRequest request) {
        if (request.body() instanceof AttemptBody) {
            throw new UnguardedRequestException("the client is already guarded");
        }
        return guard.covers(request.method().name(), URI.create(request.url()));
    }

    /** Waits for an attempt. Unlike the blocking call of the SDK, this can be interrupted. */
    private static HttpResponse await(CompletableFuture<HttpResponse> response) {
        try {
            return response.get();
        } catch (InterruptedException e) {
            response.cancel(true);
            CompletableFuture<?> unused = response.thenAccept(HttpResponse::close); // it may have won the race
            Thread.currentThread().interrupt();
            throw new CallInterruptedException(e);
        } catch (ExecutionException e) {
            throw e.getCause() instanceof RuntimeException cause ? cause : new OpenAIIoException("Request failed", e);
        }
    }

    private HttpResponse send(HttpRequest request, Attempts attempts) {
        try {
            return new Response(guard.send(neutral(request), attempt -> {
                try {
                    HttpResponse response = attempts.send(request.toBuilder()
                            .replaceAllHeaders(attempt.headers().map())
                            .body(new AttemptBody(attempt.body(), contentType(request)))
                            .build());
                    return new ProviderResponse(response.statusCode(), neutral(response.headers()), new Body(response));
                } catch (OpenAIRetryableException e) {
                    // The SDK asks for a repetition, for example with a fresh token after a 401.
                    throw new ProviderException(
                            new Failure(0, NO_HEADERS, true, false, "OpenAIRetryableException", null), e);
                }
            }));
        } catch (ProviderException e) {
            throw e.getCause() instanceof OpenAIRetryableException original ? original : e;
        } catch (IOException e) {
            throw new OpenAIIoException("Request failed", e);
        } finally {
            HttpRequestBody body = request.body();
            if (body != null) {
                body.close();
            }
        }
    }

    private static @Nullable String contentType(HttpRequest request) {
        HttpRequestBody body = request.body();
        return body == null ? null : body.contentType();
    }

    private static ProviderRequest neutral(HttpRequest request) {
        ByteArrayOutputStream content = new ByteArrayOutputStream();
        HttpRequestBody body = request.body();
        if (body != null) {
            body.writeTo(content);
        }
        return new ProviderRequest(
                request.method().name(), URI.create(request.url()), neutral(request.headers()), content.toByteArray());
    }

    private static HttpHeaders neutral(Headers headers) {
        Map<String, List<String>> values = new HashMap<>();
        for (String name : headers.names()) {
            values.put(name, headers.values(name));
        }
        return HttpHeaders.of(values, (name, value) -> true);
    }

    @Override
    public void close() {
        // The SDK calls this when the guarded client is garbage collected, too, and the original
        // client still needs the transport.
    }

    /**
     * The body of one attempt. It is not repeatable, so that the transport neither sends it again on
     * another connection nor follows a redirect with it.
     */
    private static final class AttemptBody implements HttpRequestBody {
        private final byte[] content;
        private final @Nullable String contentType;

        AttemptBody(byte[] content, @Nullable String contentType) {
            this.content = content;
            this.contentType = contentType;
        }

        @Override
        public void writeTo(OutputStream out) {
            try {
                out.write(content);
            } catch (IOException e) {
                throw new UncheckedIOException(e);
            }
        }

        @Override
        public @Nullable String contentType() {
            return contentType;
        }

        @Override
        public long contentLength() {
            return content.length;
        }

        @Override
        public boolean repeatable() {
            return false;
        }

        @Override
        public void close() {}
    }

    /** The body of a response of the SDK. Closing it closes the response. */
    private static final class Body extends InputStream {
        private final HttpResponse response;
        private final InputStream content;

        Body(HttpResponse response) {
            this.response = response;
            this.content = response.body();
        }

        @Override
        public int read() throws IOException {
            return content.read();
        }

        @Override
        public int read(byte[] target, int offset, int length) throws IOException {
            return content.read(target, offset, length);
        }

        @Override
        public int available() throws IOException {
            return content.available();
        }

        @Override
        public void close() {
            response.close();
        }
    }

    /** A guarded response in the shape of the SDK. */
    private static final class Response implements HttpResponse {
        private final ProviderResponse response;
        private final Headers headers;

        Response(ProviderResponse response) {
            this.response = response;
            this.headers = Headers.builder().putAll(response.headers().map()).build();
        }

        @Override
        public int statusCode() {
            return response.status();
        }

        @Override
        public Headers headers() {
            return headers;
        }

        @Override
        public InputStream body() {
            return response.body();
        }

        @Override
        public void close() {
            try {
                response.close();
            } catch (IOException e) {
                throw new UncheckedIOException(e);
            }
        }
    }
}
