package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import io.github.yazeedx0.usagegate.internal.SharedData;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import org.jspecify.annotations.Nullable;

/** One verified kind of provider error that is never billed. */
record NonBillable(
        String provider, String api, long httpStatus, String errorType, Instant verifiedAt, Instant expiresAt) {

    /** Reads the shared registry. It is empty until experiments verify an entry. */
    static List<NonBillable> builtin() {
        List<@Nullable Object> entries =
                Json.list(Json.parseObject(SharedData.nonBillableRegistry()).get("entries"));
        if (entries == null) {
            throw new IllegalStateException("the non-billable registry in the UsageGate jar is not readable");
        }
        List<NonBillable> registry = new ArrayList<>();
        for (Object entry : entries) {
            registry.add(parse(entry));
        }
        return List.copyOf(registry);
    }

    static NonBillable parse(@Nullable Object entry) {
        Map<String, @Nullable Object> fields = Json.object(entry);
        if (fields == null || !(fields.get("http_status") instanceof JsonNumber status)) {
            throw new IllegalStateException("a non-billable registry entry is not readable");
        }
        return new NonBillable(
                String.valueOf(fields.get("provider")),
                String.valueOf(fields.get("api")),
                status.toLong().orElseThrow(),
                String.valueOf(fields.get("error_type")),
                OffsetDateTime.parse(String.valueOf(fields.get("verified_at"))).toInstant(),
                OffsetDateTime.parse(String.valueOf(fields.get("expires_at"))).toInstant());
    }

    /** Returns what a failure proves about the cost of an attempt. */
    static Outcome classify(Failure failure, String provider, String api, List<NonBillable> registry, Instant at) {
        if (failure.preConnect() && failure.status() == 0) {
            return Outcome.NOT_DISPATCHED;
        }
        boolean free = registry.stream()
                .anyMatch(entry -> entry.provider.equals(provider)
                        && entry.api.equals(api)
                        && entry.httpStatus == failure.status()
                        && entry.errorType.equals(failure.type())
                        && !at.isBefore(entry.verifiedAt)
                        && at.isBefore(entry.expiresAt));
        return free ? Outcome.REJECTED_UNBILLED : Outcome.UNCERTAIN;
    }
}
