package io.github.yazeedx0.usagegate;

import java.net.URI;
import java.net.http.HttpHeaders;

/** A request to a provider, independent of the HTTP client that sends it. */
public final class ProviderRequest {
    private final String method;
    private final URI uri;
    private final HttpHeaders headers;
    private final byte[] body;

    /**
     * Creates a request.
     *
     * @param method the HTTP method
     * @param uri the full URI
     * @param headers the headers
     * @param body the complete body; it is not copied, so do not change it
     */
    public ProviderRequest(String method, URI uri, HttpHeaders headers, byte[] body) {
        this.method = method;
        this.uri = uri;
        this.headers = headers;
        this.body = body;
    }

    /**
     * Returns the method.
     *
     * @return the HTTP method
     */
    public String method() {
        return method;
    }

    /**
     * Returns the URI.
     *
     * @return the full URI
     */
    public URI uri() {
        return uri;
    }

    /**
     * Returns the headers.
     *
     * @return the headers
     */
    public HttpHeaders headers() {
        return headers;
    }

    /**
     * Returns the body.
     *
     * @return the bytes to send; not a copy
     */
    public byte[] body() {
        return body;
    }
}
