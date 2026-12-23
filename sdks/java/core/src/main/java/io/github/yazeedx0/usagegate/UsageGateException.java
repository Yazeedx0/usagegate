package io.github.yazeedx0.usagegate;

import org.jspecify.annotations.Nullable;

/** The base of every error that UsageGate reports. */
public class UsageGateException extends RuntimeException {
    private static final long serialVersionUID = 1L;

    /**
     * Creates an exception.
     *
     * @param message what happened; it never contains credentials or prompts
     */
    public UsageGateException(String message) {
        super(message);
    }

    /**
     * Creates an exception with a cause.
     *
     * @param message what happened; it never contains credentials or prompts
     * @param cause the underlying failure, if any
     */
    public UsageGateException(String message, @Nullable Throwable cause) {
        super(message, cause);
    }
}
