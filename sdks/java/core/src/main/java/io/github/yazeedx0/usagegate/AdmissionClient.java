package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonException;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import io.github.yazeedx0.usagegate.internal.ServerConnection;
import io.github.yazeedx0.usagegate.money.Money;
import io.github.yazeedx0.usagegate.pricing.BoundQuality;
import io.github.yazeedx0.usagegate.pricing.Measurement;
import io.github.yazeedx0.usagegate.pricing.Quote;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.time.DateTimeException;
import java.time.Duration;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.OptionalLong;
import java.util.concurrent.ThreadLocalRandom;
import org.jspecify.annotations.Nullable;

/** Asks the server for decisions. Every request is idempotent, so it can be repeated. */
final class AdmissionClient {
    private static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(5);
    private static final long FIRST_DELAY_MILLIS = 50;
    private static final long MAX_DELAY_MILLIS = 1000;
    private static final int MAX_REPLY = 1 << 20;

    // What this SDK needs a server to read. See the UsageGate-Contracts header.
    private static final String MEASUREMENT = "measurement";
    private static final int MEASUREMENT_VERSION = 1;
    private static final String REPORT = "report";
    private static final int REPORT_VERSION = 1;

    private final ServerConnection server;
    private final Duration timeout;
    private final Runnable onAnswer;

    /**
     * @param onAnswer called when the server answered a request
     */
    AdmissionClient(ServerConnection server, Duration timeout, Runnable onAnswer) {
        this.server = server;
        this.timeout = timeout;
        this.onAnswer = onAnswer;
    }

    /**
     * An admission.
     *
     * @param boundNano the bound of one attempt
     * @param deadline when the reservation expires, if the server said so
     */
    record Admitted(long holdNano, long boundNano, @Nullable Instant deadline) {}

    /**
     * @param strict refuse the call unless the server verifies the bound
     */
    record Request(
            String reservationId,
            String logicalCallId,
            Map<String, String> tags,
            Bound bound,
            boolean strict,
            Duration lease,
            @Nullable String customer) {
        Map<String, @Nullable Object> body() {
            Map<String, @Nullable Object> body = new HashMap<>();
            body.put("reservation_id", reservationId);
            body.put("logical_call_id", logicalCallId);
            body.put("tags", tags);
            body.put("provider", bound.provider());
            body.put("api", bound.api());
            body.put("model", bound.model());
            body.put("lease_seconds", lease.toSeconds());
            Measurement measurement = bound.measurement();
            if (measurement == null) {
                body.put("bound_nano", bound.nano());
                body.put("bound_quality", bound.quality().wire());
            } else {
                body.put("measurements", List.of(document(measurement)));
                if (strict) {
                    body.put("require_verified", true);
                }
            }
            if (customer != null) {
                body.put("customer", customer);
            }
            return body;
        }
    }

    /** Every field is always present: a missing number could be read as zero. */
    static Map<String, @Nullable Object> document(Measurement measurement) {
        Map<String, @Nullable Object> document = new HashMap<>();
        document.put("v", MEASUREMENT_VERSION);
        document.put("protocol", measurement.protocol());
        document.put("text_bytes", measurement.textBytes());
        document.put("messages", measurement.messages());
        document.put("tools", measurement.tools());
        document.put("token_ids", measurement.tokenIds());
        document.put("output_cap", measurement.outputCap());
        document.put("choices", measurement.choices());
        document.put("reasoning_disabled", measurement.reasoningDisabled());
        document.put("cache_writes", measurement.cacheWrites());
        document.put("requested", measurement.requested());
        document.put("unsupported", measurement.unsupported());
        return document;
    }

    Admitted admit(Request request) {
        boolean measured = request.bound().measurement() != null;
        ServerConnection.Reply reply = post("/v1/admissions", request.body(), measured);
        Map<String, @Nullable Object> result = result(reply, request.reservationId());
        // A server that ignores what it does not know would reserve something else than was asked for,
        // or could not price the usage later. The caller abandons the reservation.
        if (measured && result.get("bound_nano") == null) {
            throw new IncompatibleServerException(MEASUREMENT);
        }
        if (reply.reads(REPORT) < REPORT_VERSION) {
            throw new IncompatibleServerException(REPORT);
        }
        long bound = measured ? boundNano(result) : request.bound().nano();
        return decision(result, request.reservationId(), bound, bound);
    }

    Admitted topUp(String reservationId, String topUpId, long nano) {
        ServerConnection.Reply reply = post(
                "/v1/admissions/" + reservationId + "/topups", Map.of("topup_id", topUpId, "amount_nano", nano), false);
        return decision(result(reply, reservationId), reservationId, 0, nano);
    }

    Admitted extend(String reservationId, Duration lease) {
        ServerConnection.Reply reply =
                post("/v1/admissions/" + reservationId + "/extend", Map.of("seconds", lease.toSeconds()), false);
        return decision(result(reply, reservationId), reservationId, 0, 0);
    }

    Quote quote(Measurement measurement) {
        ServerConnection.Reply reply = post(
                "/v1/quotes",
                Map.of(
                        "provider", measurement.provider(),
                        "api", measurement.api(),
                        "model", measurement.model(),
                        "measurement", document(measurement)),
                true);
        Map<String, @Nullable Object> result = parse(reply);
        String model = text(result.get("model"));
        if (model == null) {
            throw malformed("it has no model");
        }
        return new Quote(
                measurement,
                model,
                count(result, "input_tokens"),
                count(result, "output_tokens"),
                boundNano(result),
                quality(result),
                texts(result.get("reasons")));
    }

    /**
     * Repeats one request, byte for byte, until the server decides or time runs out.
     *
     * @param measured whether the request needs the measurement contract
     */
    private ServerConnection.Reply post(
            String path, Map<String, ? extends @Nullable Object> document, boolean measured) {
        byte[] body = Json.canonical(document).getBytes(StandardCharsets.UTF_8);
        Duration perRequest = timeout.compareTo(REQUEST_TIMEOUT) < 0 ? timeout : REQUEST_TIMEOUT;
        long giveUp = System.nanoTime() + timeout.toNanos();
        for (int attempt = 0; ; attempt++) {
            String problem;
            IOException cause = null;
            long retryAfterSeconds = -1;
            try {
                CallInterruptedException.check();
                ServerConnection.Reply reply = server.post(path, body, false, perRequest, MAX_REPLY);
                switch (reply.status()) {
                    case 200 -> {
                        onAnswer.run();
                        return reply;
                    }
                    case 429, 502, 503, 504 -> {
                        problem = "HTTP " + reply.status();
                        retryAfterSeconds = reply.retryAfterSeconds();
                    }
                    default -> throw rejection(reply, measured);
                }
            } catch (InterruptedException e) {
                throw CallInterruptedException.restoring(e);
            } catch (IOException e) {
                problem = String.valueOf(e.getMessage());
                cause = e;
            }
            long delay = delayMillis(attempt, retryAfterSeconds);
            if (System.nanoTime() + delay * 1_000_000 - giveUp > 0) {
                throw new EnforcementUnavailableException(
                        "no decision for " + path + " within " + timeout + ": " + problem, cause);
            }
            try {
                Thread.sleep(delay);
            } catch (InterruptedException e) {
                throw CallInterruptedException.restoring(e);
            }
        }
    }

    /**
     * Follows a Retry-After of up to one second. Jitter keeps the callers of one hot budget from
     * retrying in lockstep.
     */
    private static long delayMillis(int attempt, long retryAfterSeconds) {
        double sample = ThreadLocalRandom.current().nextDouble();
        if (retryAfterSeconds >= 0) {
            return (long) (Math.min(retryAfterSeconds * 1000, MAX_DELAY_MILLIS) * (1 + 0.25 * sample));
        }
        return (long) (Math.min(FIRST_DELAY_MILLIS << Math.min(attempt, 10), MAX_DELAY_MILLIS) * (0.5 + 0.5 * sample));
    }

    private static Map<String, @Nullable Object> parse(ServerConnection.Reply reply) {
        try {
            return Json.parseObject(reply.body());
        } catch (JsonException e) {
            throw malformed("it is not a JSON object");
        }
    }

    private static Map<String, @Nullable Object> result(ServerConnection.Reply reply, String reservationId) {
        Map<String, @Nullable Object> result = parse(reply);
        if (!reservationId.equals(result.get("reservation_id"))) {
            throw malformed("it is about another reservation");
        }
        return result;
    }

    /**
     * @param requested the amount that a denial names
     */
    private static Admitted decision(
            Map<String, @Nullable Object> result, String reservationId, long bound, long requested) {
        if ("denied".equals(result.get("decision"))) {
            throw new BudgetExceededException(
                    reservationId, text(result.get("denied_node")), text(result.get("denied_reason")), requested);
        }
        if (!"admitted".equals(result.get("decision"))) {
            throw malformed("it has no decision");
        }
        String deadline = text(result.get("deadline"));
        try {
            return new Admitted(
                    count(result, "hold_nano"),
                    bound,
                    deadline == null ? null : OffsetDateTime.parse(deadline).toInstant());
        } catch (DateTimeException e) {
            throw malformed("its deadline is not a time");
        }
    }

    private static long boundNano(Map<String, @Nullable Object> result) {
        long nano = count(result, "bound_nano");
        if (nano < 1 || nano > Money.MAX_BOUND_NANO) {
            throw malformed("its bound is outside the limits");
        }
        return nano;
    }

    private static BoundQuality quality(Map<String, @Nullable Object> result) {
        for (BoundQuality quality : BoundQuality.values()) {
            if (quality.wire().equals(result.get("bound_quality"))) {
                return quality;
            }
        }
        throw malformed("it has no bound_quality");
    }

    private static @Nullable String text(@Nullable Object value) {
        return value instanceof String text ? text : null;
    }

    private static List<String> texts(@Nullable Object value) {
        List<String> texts = new ArrayList<>();
        List<@Nullable Object> list = Json.list(value);
        for (Object item : list == null ? List.of() : list) {
            if (item instanceof String text) {
                texts.add(text);
            }
        }
        return texts;
    }

    /** Reads an amount or a count that is sent as a JSON number or as a decimal string. */
    private static long count(Map<String, @Nullable Object> result, String name) {
        Object value = result.get(name);
        OptionalLong count = OptionalLong.empty();
        if (value instanceof JsonNumber number) {
            count = number.toLong();
        } else if (value instanceof String digits) {
            count = new JsonNumber(digits).toLong();
        }
        if (count.isEmpty() || count.getAsLong() < 0) {
            throw malformed("it has no " + name);
        }
        return count.getAsLong();
    }

    private static AdmissionRejectedException malformed(String detail) {
        return new AdmissionRejectedException(200, "invalid_response", "malformed admission response: " + detail);
    }

    private static UsageGateException rejection(ServerConnection.Reply reply, boolean measured) {
        int status = reply.status();
        String code = null;
        String message = null;
        List<String> reasons = List.of();
        try {
            Map<String, @Nullable Object> error =
                    Json.object(Json.parseObject(reply.body()).get("error"));
            if (error != null) {
                code = text(error.get("code"));
                message = text(error.get("message"));
                reasons = texts(error.get("reasons"));
            }
        } catch (JsonException e) {
            // A proxy may answer with a page of its own; the status says enough.
        }
        code = code == null ? "error" : code;
        message = message == null ? "HTTP " + status : message;
        // These two are how a server answers a path or a body that it does not know.
        if (measured && (status == 404 || status == 422)) {
            if (reply.reads(MEASUREMENT) < MEASUREMENT_VERSION || code.equals("unsupported_contract")) {
                return new IncompatibleServerException(MEASUREMENT);
            }
            if (code.equals("unbounded_request")) {
                return new UnboundedRequestException(reasons.isEmpty() ? List.of(message) : reasons, status, code);
            }
        }
        return new AdmissionRejectedException(status, code, message);
    }
}
