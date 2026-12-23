package io.github.yazeedx0.usagegate.internal;

import io.github.yazeedx0.usagegate.usage.UsageEvidence;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import io.github.yazeedx0.usagegate.usage.UsageReport;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import org.jspecify.annotations.Nullable;

/**
 * One immutable fact of one reservation. The spool adds its instance id and sequence number.
 *
 * <p>The server rejects a whole batch if one fact in it is invalid, so the factories take only data
 * that was validated before, and clip provider-supplied text.
 *
 * @param sequence orders the facts of one reservation
 */
public record Fact(
        String eventId,
        Kind kind,
        String reservationId,
        long sequence,
        Instant occurredAt,
        Map<String, @Nullable Object> details) {

    public enum Kind {
        ATTEMPT_INTENT("attempt_intent"),
        ATTEMPT_FINISHED("attempt_finished"),
        RESERVATION_SETTLED("reservation_settled"),
        RESERVATION_ABANDONED("reservation_abandoned"),
        RESERVATION_RELEASED("reservation_released");

        private final String wire;

        Kind(String wire) {
            this.wire = wire;
        }
    }

    /** What is known about the usage, with the request parameters that the server needs to price it. */
    public record PricedUsage(UsageEvidence evidence, String modelRequested, Map<String, String> requested) {}

    /**
     * The result of an attempt.
     *
     * @param httpStatus 0 if no response arrived
     */
    public record Finish(
            int attemptNo,
            String intentId,
            String outcome,
            int httpStatus,
            @Nullable String providerRequestId,
            @Nullable String errorClass,
            @Nullable PricedUsage usage) {}

    /** The name and version of this SDK. */
    static final String SDK = "usagegate-java 0.1.0";

    private static final int REPORT_VERSION = 1;
    private static final String REPORT = "report";
    private static final DateTimeFormatter SECONDS =
            DateTimeFormatter.ofPattern("uuuu-MM-dd'T'HH:mm:ss'+00:00'", Locale.ROOT);
    private static final DateTimeFormatter MICROSECONDS =
            DateTimeFormatter.ofPattern("uuuu-MM-dd'T'HH:mm:ss.SSSSSS'+00:00'", Locale.ROOT);

    private static Fact of(
            Kind kind, String reservationId, long sequence, Instant at, Map<String, @Nullable Object> details) {
        return new Fact(Uuid7.next(), kind, reservationId, sequence, at, details);
    }

    /** An attempt is about to be sent. */
    public static Fact intent(String reservationId, long sequence, Instant at, int attemptNo, String intentId) {
        return of(
                Kind.ATTEMPT_INTENT,
                reservationId,
                sequence,
                at,
                Map.of("attempt_no", attemptNo, "intent_id", intentId));
    }

    /** How an attempt ended. */
    public static Fact finished(String reservationId, long sequence, Instant at, Finish result) {
        Map<String, @Nullable Object> details = new HashMap<>();
        details.put("attempt_no", result.attemptNo());
        details.put("intent_id", result.intentId());
        details.put("outcome", result.outcome());
        if (result.httpStatus() >= 100 && result.httpStatus() <= 599) {
            details.put("http_status", result.httpStatus());
        }
        String requestId = Texts.clip(result.providerRequestId());
        if (!requestId.isEmpty()) {
            details.put("provider_request_id", requestId);
        }
        String errorClass = Texts.clip(result.errorClass());
        if (!errorClass.isEmpty()) {
            details.put("error_class", errorClass);
        }
        PricedUsage usage = result.usage();
        if (usage != null) {
            if (usage.evidence() instanceof UsageReport report) {
                details.put(REPORT, document(report, usage, at));
            } else if (usage.evidence() instanceof UsageRecord record) {
                details.put("usage", document(record, usage, at));
            }
        }
        return of(Kind.ATTEMPT_FINISHED, reservationId, sequence, at, details);
    }

    /** Closes a reservation that dispatched attempts. */
    public static Fact settled(
            String reservationId, long sequence, Instant at, int attempts, Map<String, String> tags) {
        return of(Kind.RESERVATION_SETTLED, reservationId, sequence, at, Map.of("attempts", attempts, "tags", tags));
    }

    /** Closes a reservation that dispatched nothing. */
    public static Fact abandoned(String reservationId, long sequence, Instant at) {
        return of(Kind.RESERVATION_ABANDONED, reservationId, sequence, at, Map.of());
    }

    /** Carries the evidence that a crashed process never dispatched a reservation. */
    public static Fact released(String reservationId, Instant at, String instanceId, long highestLocalSeq) {
        return of(
                Kind.RESERVATION_RELEASED,
                reservationId,
                1,
                at,
                Map.of(
                        "evidence",
                        Map.of(
                                "spool_instance_id",
                                instanceId,
                                "highest_local_seq",
                                highestLocalSeq,
                                "integrity_ok",
                                true,
                                "gap_free",
                                true)));
    }

    private static Map<String, @Nullable Object> document(UsageReport report, PricedUsage usage, Instant at) {
        UsageReport.StreamEnd stream = report.stream();
        Map<String, @Nullable Object> document = new HashMap<>();
        document.put("v", REPORT_VERSION);
        document.put("provider", report.provider());
        document.put("api", report.api());
        document.put("protocol", report.protocol());
        document.put("model_requested", usage.modelRequested());
        document.put("model", report.model());
        document.put("requested", usage.requested());
        document.put("occurred_at", timestamp(at));
        document.put("usage", report.counters());
        document.put("service_tier", report.serviceTier());
        document.put("status", report.status());
        document.put("items", report.items());
        document.put("unreadable", report.unreadable());
        document.put(
                "stream",
                stream == null
                        ? null
                        : Map.of(
                                "interrupted", stream.interrupted(),
                                "errored", stream.errored(),
                                "ended", stream.ended(),
                                "totals", stream.totals()));
        document.put("batch", false);
        document.put("ignored", List.of());
        document.put("sdk", SDK);
        return document;
    }

    private static Map<String, @Nullable Object> document(UsageRecord record, PricedUsage usage, Instant at) {
        String model = Texts.clip(record.model());
        Map<String, @Nullable Object> document = new HashMap<>();
        document.put("provider", record.provider());
        document.put("api", record.api());
        document.put("model_requested", usage.modelRequested());
        // A clipped model name would be a different model.
        document.put("model", !model.isEmpty() && model.equals(record.model()) ? model : null);
        document.put("status", record.status().wire());
        document.put("confirmed", record.confirmed());
        document.put("lower_bounds", record.lowerBounds());
        document.put("estimated", Map.of());
        document.put("unknown", record.unknown());
        document.put("attributes", record.attributes());
        document.put("requested", usage.requested());
        document.put("occurred_at", timestamp(at));
        document.put("source", record.source());
        return document;
    }

    /** Returns the canonical JSON of the fact at its position in a spool. */
    public byte[] encode(String instanceId, long localSeq) {
        Map<String, @Nullable Object> document = new HashMap<>(details);
        // Only a report needs the newer version, so that everything else stays as it always was.
        document.put("v", details.containsKey(REPORT) ? 2 : 1);
        document.put("event_id", eventId);
        document.put("instance_id", instanceId);
        document.put("local_seq", localSeq);
        document.put("sequence", sequence);
        document.put("reservation_id", reservationId);
        document.put("occurred_at", timestamp(occurredAt));
        document.put("kind", kind.wire);
        return Json.canonical(document).getBytes(StandardCharsets.UTF_8);
    }

    /** Formats UTC with an explicit offset, and microseconds only if there are any, as every SDK does. */
    static String timestamp(Instant at) {
        OffsetDateTime utc = at.atOffset(ZoneOffset.UTC);
        return (utc.getNano() / 1000 == 0 ? SECONDS : MICROSECONDS).format(utc);
    }
}
