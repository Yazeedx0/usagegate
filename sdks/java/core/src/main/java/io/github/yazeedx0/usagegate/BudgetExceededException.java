package io.github.yazeedx0.usagegate;

import org.jspecify.annotations.Nullable;

/** A budget cannot hold the bound of the call. Nothing was sent to the provider. */
public final class BudgetExceededException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    /** The refused reservation. */
    private final String reservationId;
    /** The budget that refused, if the server named it. */
    private final @Nullable String node;
    /** The reason of the server, if any. */
    private final @Nullable String reason;
    /** The refused amount in nano-USD. */
    private final long requestedNano;

    BudgetExceededException(String reservationId, @Nullable String node, @Nullable String reason, long requestedNano) {
        super("budget " + node + " denied " + requestedNano + " nano-USD: " + reason);
        this.reservationId = reservationId;
        this.node = node;
        this.reason = reason;
        this.requestedNano = requestedNano;
    }

    /**
     * Returns the id of the refused reservation.
     *
     * @return a UUIDv7
     */
    public String reservationId() {
        return reservationId;
    }

    /**
     * Returns the id of the budget that denied the call.
     *
     * @return the budget node, or null if the server named none
     */
    public @Nullable String node() {
        return node;
    }

    /**
     * Returns why the budget denied the call.
     *
     * @return a reason such as {@code insufficient_headroom}, or null if the server gave none
     */
    public @Nullable String reason() {
        return reason;
    }

    /**
     * Returns the amount that was requested.
     *
     * @return nano-USD
     */
    public long requestedNano() {
        return requestedNano;
    }
}
