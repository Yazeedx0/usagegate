package io.github.yazeedx0.usagegate;

import java.io.IOException;
import java.io.InputStream;
import java.net.http.HttpHeaders;

/**
 * A provider's response, independent of the HTTP client that received it.
 *
 * @param status the HTTP status
 * @param headers the headers
 * @param body the body; closing it must release the connection
 */
public record ProviderResponse(int status, HttpHeaders headers, InputStream body) implements AutoCloseable {
    @Override
    public void close() throws IOException {
        body.close();
    }

    boolean isEventStream() {
        String type = headers.firstValue("Content-Type").orElse("");
        int parameters = type.indexOf(';');
        return (parameters < 0 ? type : type.substring(0, parameters)).strip().equalsIgnoreCase("text/event-stream");
    }

    /** Returns the encoding that hides the content, or an empty string. */
    String encoding() {
        String encoding = headers.firstValue("Content-Encoding").orElse("");
        return encoding.equalsIgnoreCase("identity") ? "" : encoding;
    }

    String requestId() {
        return headers.firstValue("X-Request-Id")
                .or(() -> headers.firstValue("Request-Id"))
                .orElse("");
    }
}
