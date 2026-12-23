package io.github.yazeedx0.usagegate.pricing;

import java.util.List;
import java.util.Map;

/**
 * What the server would reserve now for one attempt of a request, with the evidence behind it.
 *
 * @param measurement what the server knows about the request
 * @param model the model whose prices apply to the requested one
 * @param inputTokens the bound for input tokens
 * @param outputTokens the bound for output tokens
 * @param holdNano the worst-case cost in nano-USD
 * @param quality the evidence class
 * @param reasons why the quality is not {@link BoundQuality#VERIFIED}
 */
public record Quote(
        Measurement measurement,
        String model,
        long inputTokens,
        long outputTokens,
        long holdNano,
        BoundQuality quality,
        List<String> reasons) {
    /** Copies the reasons. */
    public Quote {
        reasons = List.copyOf(reasons);
    }

    /**
     * Returns the provider.
     *
     * @return the provider name
     */
    public String provider() {
        return measurement.provider();
    }

    /**
     * Returns the API.
     *
     * @return the API name
     */
    public String api() {
        return measurement.api();
    }

    /**
     * Returns the requested model.
     *
     * @return the model name in the request
     */
    public String modelRequested() {
        return measurement.model();
    }

    /**
     * Returns the price-relevant request parameters.
     *
     * @return the parameters, such as {@code service_tier}
     */
    public Map<String, String> requested() {
        return measurement.requested();
    }
}
