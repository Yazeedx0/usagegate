package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageEvidence;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import org.jspecify.annotations.Nullable;

/**
 * The evidence for a successful attempt.
 *
 * @param usage what the provider reported, from {@link Usage#fromResponse} or {@link Usage#stream}.
 *     For a provider that they do not know, quantities as a {@link UsageRecord}. Null if there is no
 *     evidence: the cost is then uncertain, not zero.
 * @param httpStatus the HTTP status, or 0 if there is none
 * @param requestId the provider's request id, if any
 */
public record Settlement(
        @Nullable UsageEvidence usage,
        int httpStatus,
        @Nullable String requestId) {
    /**
     * Returns the evidence of a normal response.
     *
     * @param usage what is known about the usage, or null
     * @return the settlement
     */
    public static Settlement of(@Nullable UsageEvidence usage) {
        return new Settlement(usage, 200, null);
    }
}
