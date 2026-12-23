package io.github.yazeedx0.usagegate;

import org.jspecify.annotations.Nullable;

/**
 * One dispatch to the provider. Its intent is durable, so it counts as possibly billed until it is
 * reported otherwise.
 */
public final class Attempt {
    final String intentId;

    @Nullable
    Outcome outcome;

    boolean succeeded;

    private final Reservation reservation;
    private final int number;

    Attempt(Reservation reservation, int number, String intentId) {
        this.reservation = reservation;
        this.number = number;
        this.intentId = intentId;
    }

    /**
     * Returns the position of the attempt in its reservation.
     *
     * @return a number, from 1
     */
    public int number() {
        return number;
    }

    /** Reports that the provider answered. The usage follows with {@link Reservation#settle}. */
    public void succeed() {
        reservation.succeed(this);
    }

    /**
     * Durably reports a failed attempt.
     *
     * @param error what ended the attempt; a {@link ProviderException} describes an error response
     * @return what the error proves about the cost
     */
    public Outcome fail(Throwable error) {
        return reservation.fail(this, Failure.of(error));
    }
}
