package io.github.yazeedx0.usagegate;

/** A provider request that the guard cannot account for. It was not sent. See {@link Guard}. */
public final class UnguardedRequestException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    /**
     * Creates an exception.
     *
     * @param reason why the request cannot be metered
     */
    public UnguardedRequestException(String reason) {
        super("request not sent, because it cannot be metered: " + reason);
    }
}
