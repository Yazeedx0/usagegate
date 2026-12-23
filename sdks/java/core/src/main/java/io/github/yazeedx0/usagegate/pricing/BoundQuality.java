package io.github.yazeedx0.usagegate.pricing;

/** The evidence class of a cost bound. */
public enum BoundQuality {
    /**
     * Unexpired evidence for every billable dimension, and provider-verified prices. Strict budgets
     * admit nothing else.
     */
    VERIFIED("verified"),
    /** Every dimension is covered, but some evidence is unverified or expired. */
    PROVISIONAL("provisional"),
    /** At least one billable dimension is not covered. */
    PARTIAL("partial");

    private final String wire;

    BoundQuality(String wire) {
        this.wire = wire;
    }

    /**
     * Returns the name in the UsageGate contract.
     *
     * @return the lower-case name
     */
    public String wire() {
        return wire;
    }
}
