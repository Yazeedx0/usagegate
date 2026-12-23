package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.usage.UsageEvidence;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import io.github.yazeedx0.usagegate.usage.UsageReport;
import io.github.yazeedx0.usagegate.usage.UsageStatus;
import org.jspecify.annotations.Nullable;

/** What is known about the cost of one attempt. */
public enum Outcome {
    /**
     * The provider answered, and what it said about its usage was recorded. The server decides whether
     * that proves an exact cost, a lower bound or nothing.
     */
    REPORTED("reported"),
    /** The application stated complete usage. */
    EXACT("exact"),
    /** The application stated usage that proves a part of the cost. */
    LOWER_BOUND("lower_bound"),
    /** The attempt may have been billed; the cost is unknown. */
    UNCERTAIN("uncertain"),
    /** The attempt provably never reached the provider. */
    NOT_DISPATCHED("not_dispatched"),
    /** The provider refused the attempt in a way that is verified to be free. */
    REJECTED_UNBILLED("rejected_unbilled");

    private final String wire;

    Outcome(String wire) {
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

    boolean isFree() {
        return this == NOT_DISPATCHED || this == REJECTED_UNBILLED;
    }

    static Outcome of(@Nullable UsageEvidence usage) {
        if (usage instanceof UsageReport) {
            return REPORTED;
        }
        if (!(usage instanceof UsageRecord record)
                || (record.confirmed().isEmpty() && record.lowerBounds().isEmpty())) {
            return UNCERTAIN;
        }
        return record.status() == UsageStatus.COMPLETE ? EXACT : LOWER_BOUND;
    }
}
