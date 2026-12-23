package io.github.yazeedx0.usagegate.usage;

import java.util.Map;
import org.jspecify.annotations.Nullable;

/**
 * The usage counters that a provider reported for one attempt, without content and without
 * interpretation. The server decides what they mean, whether they are final and what they cost.
 *
 * <p>{@link Usage#fromResponse} and {@link UsageStream} make reports.
 */
public final class UsageReport implements UsageEvidence {
    /**
     * How a stream ended.
     *
     * @param interrupted the caller stopped reading, or the connection broke
     * @param errored the provider sent an error event
     * @param ended the provider said that the generation is over
     * @param totals the usage that arrived last covers the whole generation
     */
    public record StreamEnd(boolean interrupted, boolean errored, boolean ended, boolean totals) {}

    private final Collector source;
    private final @Nullable StreamEnd stream;

    /**
     * Takes over what a collector found, which respects the limits of the contract. The server
     * refuses a whole batch of facts for one report that does not, so nobody else can make one.
     */
    UsageReport(Collector source, @Nullable StreamEnd stream) {
        this.source = source;
        this.stream = stream;
    }

    @Override
    public String provider() {
        return source.provider;
    }

    @Override
    public String api() {
        return source.api();
    }

    /**
     * Returns the provider whose response schema the answer follows.
     *
     * @return the provider name; it differs from {@link #provider} for a compatible API
     */
    public String protocol() {
        return source.protocol();
    }

    @Override
    public @Nullable String model() {
        return source.model;
    }

    /**
     * Returns the provider's usage object, under the provider's own field names. Integers are {@link
     * Long}, other numbers are decimal text, and text that is not a price-relevant identifier is
     * empty.
     *
     * @return the counters, or null if there were none or they could not be read. It never means
     *     zero.
     */
    public @Nullable Map<String, @Nullable Object> counters() {
        return source.usage;
    }

    /**
     * Returns the executed service tier, where the provider reports it beside the counters.
     *
     * @return the tier, or null
     */
    public @Nullable String serviceTier() {
        return source.serviceTier;
    }

    /**
     * Returns the status of a response of the OpenAI Responses API.
     *
     * @return the status, or null
     */
    public @Nullable String status() {
        return source.status;
    }

    /**
     * Returns the number of output items by type, because some are billed for each call.
     *
     * @return the numbers; only the OpenAI Responses API has such items
     */
    public Map<String, Integer> items() {
        return source.items;
    }

    /**
     * Returns how many events or usage objects could not be read.
     *
     * @return the number
     */
    public int unreadable() {
        return source.unreadable;
    }

    /**
     * Returns how the stream ended.
     *
     * @return the end, or null if the answer was not streamed
     */
    public @Nullable StreamEnd stream() {
        return stream;
    }
}
