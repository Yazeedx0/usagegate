package io.github.yazeedx0.usagegate.usage;

import java.util.List;
import java.util.Map;
import org.jspecify.annotations.Nullable;

/**
 * The usage of one attempt as billable quantities, stated by the application. It is for providers
 * whose answers {@link Usage#fromResponse} cannot read; those of the others are reported as they
 * came, and the server interprets them.
 *
 * <p>Quantities map a billable dimension, such as {@code input.text}, to a count. Subtract nested
 * counters from their parent, so that no token is counted twice.
 *
 * @param provider the provider, such as {@link Usage#OPENAI}
 * @param api the API, such as {@link Usage#CHAT_COMPLETIONS}
 * @param model the model the provider reported, or null if it reported none
 * @param status how strong the evidence is
 * @param confirmed final quantities
 * @param lowerBounds quantities that may still have grown
 * @param unknown the dimensions whose final quantity is not known
 * @param attributes executed price-relevant attributes, such as {@code service_tier}
 * @param source which part of the response the usage came from
 * @param notes attribution decisions; they are not sent to the server
 */
public record UsageRecord(
        String provider,
        String api,
        @Nullable String model,
        UsageStatus status,
        Map<String, Long> confirmed,
        Map<String, Long> lowerBounds,
        List<String> unknown,
        Map<String, String> attributes,
        String source,
        List<String> notes)
        implements UsageEvidence {

    /**
     * Copies the collections and checks that status and quantities agree.
     *
     * @throws InvalidUsageException if they do not, or if a dimension is not known
     */
    public UsageRecord {
        confirmed = Map.copyOf(confirmed);
        lowerBounds = Map.copyOf(lowerBounds);
        unknown = List.copyOf(unknown);
        attributes = Map.copyOf(attributes);
        notes = List.copyOf(notes);
        confirmed.forEach(UsageRecord::requireQuantity);
        lowerBounds.forEach(UsageRecord::requireQuantity);
        unknown.forEach(UsageRecord::requireDimension);
        for (String dimension : confirmed.keySet()) {
            if (lowerBounds.containsKey(dimension)) {
                throw new InvalidUsageException(dimension + " is both confirmed and a lower bound");
            }
        }
        boolean consistent = switch (status) {
            case COMPLETE -> lowerBounds.isEmpty() && unknown.isEmpty();
            case PARTIAL -> !lowerBounds.isEmpty() || !unknown.isEmpty();
            case MISSING -> confirmed.isEmpty() && lowerBounds.isEmpty();
        };
        if (!consistent) {
            throw new InvalidUsageException(status.wire() + " usage does not match its quantities");
        }
    }

    private static void requireQuantity(String dimension, long quantity) {
        requireDimension(dimension);
        if (quantity < 0) {
            throw new InvalidUsageException(dimension + " is negative");
        }
    }

    private static void requireDimension(String dimension) {
        if (!Usage.isKnownDimension(dimension)) {
            throw new InvalidUsageException("unknown billable dimension \"" + dimension + "\"");
        }
    }
}
