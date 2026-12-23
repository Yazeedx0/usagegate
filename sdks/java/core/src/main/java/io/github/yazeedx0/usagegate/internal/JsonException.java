package io.github.yazeedx0.usagegate.internal;

/** Text that is not acceptable JSON. The message gives a position, never content. */
public final class JsonException extends RuntimeException {
    private static final long serialVersionUID = 1L;

    public JsonException(String message) {
        super(message);
    }
}
