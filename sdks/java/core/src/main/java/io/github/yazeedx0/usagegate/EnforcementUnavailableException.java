package io.github.yazeedx0.usagegate;

import org.jspecify.annotations.Nullable;

/**
 * The server gave no decision in time. The attempt was not sent: this SDK always fails closed.
 */
public final class EnforcementUnavailableException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    EnforcementUnavailableException(String detail, @Nullable Throwable cause) {
        super("enforcement unavailable (fail_closed): " + detail, cause);
    }
}
