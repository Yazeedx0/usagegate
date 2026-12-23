package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.usage.UsageReport;
import org.jspecify.annotations.Nullable;

/**
 * The end of a guarded call whose provider answered.
 *
 * @param reservationId the id of the reservation
 * @param outcome what is known about the cost
 * @param usage what the provider reported, or null if its answer broke off. {@link
 *     UsageReport#counters} is null if the answer had no readable usage.
 */
public record Settled(
        String reservationId, Outcome outcome, @Nullable UsageReport usage) {}
