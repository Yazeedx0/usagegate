package io.github.yazeedx0.usagegate.internal;

import java.io.IOException;
import org.jspecify.annotations.Nullable;

/** A spool cannot be used. While it lasts, no call may be dispatched. */
public final class SpoolException extends IOException {
    private static final long serialVersionUID = 1L;

    public enum Kind {
        FULL,
        DAMAGED,
        CLOSED,
        /** Its process died before it stored anything. */
        UNINITIALIZED,
        FAILED
    }

    private final Kind kind;

    SpoolException(Kind kind, String message) {
        this(kind, message, null);
    }

    SpoolException(Kind kind, String message, @Nullable Throwable cause) {
        super(message, cause);
        this.kind = kind;
    }

    public Kind kind() {
        return kind;
    }
}
