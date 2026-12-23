package io.github.yazeedx0.usagegate;

import org.jspecify.annotations.Nullable;

/** The calling thread was interrupted, which cancels the call. Its interrupt flag is still set. */
public final class CallInterruptedException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    /**
     * Creates an exception.
     *
     * @param cause the interruption, if there is an exception for it
     */
    public CallInterruptedException(@Nullable Throwable cause) {
        super("the call was interrupted", cause);
    }

    /** Restores the interrupt flag, which throwing {@link InterruptedException} has cleared. */
    static CallInterruptedException restoring(InterruptedException cause) {
        Thread.currentThread().interrupt();
        return new CallInterruptedException(cause);
    }

    static void check() {
        if (Thread.currentThread().isInterrupted()) {
            throw new CallInterruptedException(null);
        }
    }
}
