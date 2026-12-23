package io.github.yazeedx0.usagegate.usage;

/** The evidence class of a {@link UsageRecord}. */
public enum UsageStatus {
    /** Final and provider-reported: it can be settled exactly. */
    COMPLETE("complete"),
    /** Proves at least the lower bounds; the rest is unknown. */
    PARTIAL("partial"),
    /** Proves nothing. It never means zero. */
    MISSING("missing");

    private final String wire;

    UsageStatus(String wire) {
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
