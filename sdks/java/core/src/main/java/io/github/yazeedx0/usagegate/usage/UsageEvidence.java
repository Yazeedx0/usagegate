package io.github.yazeedx0.usagegate.usage;

import org.jspecify.annotations.Nullable;

/**
 * Evidence for what one attempt used: what a provider reported ({@link UsageReport}), or quantities
 * that the application states itself ({@link UsageRecord}).
 */
public sealed interface UsageEvidence permits UsageReport, UsageRecord {
    /**
     * Returns the provider.
     *
     * @return the provider name
     */
    String provider();

    /**
     * Returns the API.
     *
     * @return the API name
     */
    String api();

    /**
     * Returns the model that answered.
     *
     * @return the model name, or null if the provider reported none
     */
    @Nullable
    String model();
}
