package io.github.yazeedx0.usagegate;

import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.ConnectException;
import java.net.NoRouteToHostException;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.net.http.HttpConnectTimeoutException;
import java.net.http.HttpHeaders;
import java.net.http.HttpTimeoutException;
import java.nio.channels.ClosedByInterruptException;
import java.util.Collections;
import java.util.IdentityHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CancellationException;
import java.util.concurrent.TimeoutException;
import org.jspecify.annotations.Nullable;

/**
 * What is known about a failed attempt. It holds metadata only, never message texts.
 *
 * @param status the HTTP status, or 0 if no response arrived
 * @param headers the response headers; retry rules read them
 * @param transport whether the connection failed or timed out
 * @param preConnect whether no connection was ever established, so that nothing can have been billed
 * @param type the provider's error type, or a class such as {@code timeout}
 * @param requestId the provider's request id, if any
 */
public record Failure(
        int status,
        HttpHeaders headers,
        boolean transport,
        boolean preConnect,
        String type,
        @Nullable String requestId) {
    private static final HttpHeaders NO_HEADERS = HttpHeaders.of(Map.of(), (name, value) -> true);

    /**
     * Describes an HTTP error response.
     *
     * @param status the HTTP status
     * @param headers the response headers
     * @param type the provider's error type
     * @param requestId the provider's request id, if any
     * @return the failure
     */
    public static Failure response(int status, HttpHeaders headers, String type, @Nullable String requestId) {
        return new Failure(status, headers, false, false, type, requestId);
    }

    private static Failure withoutResponse(boolean transport, boolean preConnect, String type) {
        return new Failure(0, NO_HEADERS, transport, preConnect, type, null);
    }

    /**
     * Classifies an exception by its type and its causes. An exception it does not know is not
     * retried, and its cost is uncertain.
     *
     * @param error what ended the attempt
     * @return the failure
     */
    public static Failure of(Throwable error) {
        Failure found = null;
        Set<Throwable> seen = Collections.newSetFromMap(new IdentityHashMap<>());
        for (Throwable cause = error; cause != null && seen.add(cause); cause = cause.getCause()) {
            if (cause instanceof ProviderException provider) {
                return provider.failure();
            }
            if (cause instanceof UnguardedRequestException) {
                return withoutResponse(false, true, "unguarded_request"); // refused by an inner guard
            }
            if (isCancellation(cause)) {
                return withoutResponse(false, false, "canceled");
            }
            if (isPreConnect(cause)) {
                return withoutResponse(true, true, "connect_failed");
            }
            // The most specific cause wins: libraries wrap a timeout into a plain IOException.
            if (cause instanceof SocketTimeoutException
                    || cause instanceof HttpTimeoutException
                    || cause instanceof TimeoutException
                    || (cause instanceof InterruptedIOException && "timeout".equals(cause.getMessage()))) {
                found = withoutResponse(true, false, "timeout");
            } else if (cause instanceof IOException && found == null) {
                found = withoutResponse(true, false, "connection_error");
            }
        }
        return found != null
                ? found
                : withoutResponse(false, false, error.getClass().getSimpleName());
    }

    private static boolean isCancellation(Throwable error) {
        return error instanceof CallInterruptedException
                || error instanceof InterruptedException
                || error instanceof CancellationException
                || error instanceof ClosedByInterruptException
                || (error instanceof InterruptedIOException
                        && !(error instanceof SocketTimeoutException)
                        && Thread.currentThread().isInterrupted());
    }

    /**
     * Reports whether the error proves that no connection existed. Guards send attempts that the
     * HTTP client cannot replay, so this is not the tail of an earlier, delivered request.
     */
    private static boolean isPreConnect(Throwable error) {
        // The JDK has no type of its own for a socket connect timeout; it differs only in the text.
        return error instanceof ConnectException
                || error instanceof UnknownHostException
                || error instanceof NoRouteToHostException
                || error instanceof HttpConnectTimeoutException
                || (error instanceof SocketTimeoutException
                        && error.getMessage() != null
                        && error.getMessage().toLowerCase(Locale.ROOT).startsWith("connect timed out"));
    }
}
