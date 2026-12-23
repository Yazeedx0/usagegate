package io.github.yazeedx0.usagegate;

import org.jspecify.annotations.Nullable;

/**
 * Lets a {@link Reservation#run} callback report what it knows about a failed attempt, such as an
 * HTTP error response. Other exceptions are classified by their type.
 */
public class ProviderException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    private final transient Failure failure;

    /**
     * Creates an exception.
     *
     * @param failure what is known about the failed attempt
     * @param cause the original exception, if any
     */
    public ProviderException(Failure failure, @Nullable Throwable cause) {
        super("provider error (HTTP " + failure.status() + ", " + failure.type() + ")", cause);
        this.failure = failure;
    }

    /**
     * Returns what is known about the failed attempt.
     *
     * @return the failure
     */
    public Failure failure() {
        return failure;
    }
}
