package io.github.yazeedx0.usagegate;

/**
 * A fact could not be made durable. If it comes from {@link UsageGate#reserve} or {@link
 * Reservation#begin}, the call must not be sent.
 */
public final class SpoolUnavailableException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    SpoolUnavailableException(Throwable cause) {
        super("spool unavailable: " + cause.getMessage(), cause);
    }
}
