package io.github.yazeedx0.usagegate;

import java.net.http.HttpHeaders;
import java.time.Clock;
import java.time.Duration;
import java.time.OffsetDateTime;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import java.util.OptionalDouble;
import org.jspecify.annotations.Nullable;

/**
 * Decides which failed attempts are repeated, and when. The profiles follow the official Java SDK
 * of each provider.
 */
public final class RetryProfile {
    /** Behaves like openai-java 5: it waits at most 8 seconds, whatever the server asks for. */
    public static final RetryProfile OPENAI = new RetryProfile(true, 8.0, false);
    /**
     * Behaves like anthropic-java 3: it waits as long as the server asks for, and also repeats an
     * attempt whose response body broke off.
     */
    public static final RetryProfile ANTHROPIC = new RetryProfile(true, Double.POSITIVE_INFINITY, true);
    /** Never repeats an attempt. */
    public static final RetryProfile NONE = new RetryProfile(false, 0, false);

    static final int DEFAULT_MAX_RETRIES = 2;

    private static final double INITIAL_DELAY_SECONDS = 0.5;
    private static final double MAX_DELAY_SECONDS = 8;
    // Beyond this a wait is no longer meaningful, and Duration arithmetic could overflow.
    private static final double MAX_WAIT_SECONDS = 1e9;

    private final boolean retries;
    private final double maxServerDelaySeconds;
    private final boolean droppedBody;

    private RetryProfile(boolean retries, double maxServerDelaySeconds, boolean droppedBody) {
        this.retries = retries;
        this.maxServerDelaySeconds = maxServerDelaySeconds;
        this.droppedBody = droppedBody;
    }

    /** Whether to repeat an attempt whose success response broke off. */
    boolean retriesDroppedBody() {
        return droppedBody;
    }

    boolean shouldRetry(Failure failure) {
        String directive = failure.headers().firstValue("X-Should-Retry").orElse("");
        if (!retries || directive.equals("false")) {
            return false;
        }
        int status = failure.status();
        if (status == 0) {
            return failure.transport();
        }
        return directive.equals("true") || status == 408 || status == 409 || status == 429 || status >= 500;
    }

    /**
     * Returns the pause before the next attempt.
     *
     * @param retriesTaken the number of retries so far
     * @param sample uniform in [0, 1)
     */
    Duration delay(int retriesTaken, Failure failure, double sample, Clock clock) {
        OptionalDouble server = serverDelay(failure.headers(), clock);
        double seconds;
        if (server.isPresent() && server.getAsDouble() > 0) {
            seconds = Math.min(server.getAsDouble(), maxServerDelaySeconds);
        } else {
            seconds = Math.min(INITIAL_DELAY_SECONDS * Math.pow(2, retriesTaken), MAX_DELAY_SECONDS)
                    * (1 - 0.25 * sample);
        }
        return Duration.ofNanos((long) (Math.min(seconds, MAX_WAIT_SECONDS) * 1e9));
    }

    /** Reads Retry-After-Ms, then Retry-After in seconds or as a date. */
    private static OptionalDouble serverDelay(HttpHeaders headers, Clock clock) {
        OptionalDouble millis = number(headers.firstValue("Retry-After-Ms").orElse(null));
        if (millis.isPresent()) {
            return OptionalDouble.of(millis.getAsDouble() / 1000);
        }
        String value = headers.firstValue("Retry-After").orElse(null);
        OptionalDouble seconds = number(value);
        if (value == null || seconds.isPresent()) {
            return seconds;
        }
        try {
            OffsetDateTime date = OffsetDateTime.parse(value, DateTimeFormatter.RFC_1123_DATE_TIME);
            return OptionalDouble.of(
                    Duration.between(clock.instant(), date.toInstant()).toMillis() / 1000.0);
        } catch (DateTimeParseException | ArithmeticException unusable) {
            return OptionalDouble.empty();
        }
    }

    private static OptionalDouble number(@Nullable String text) {
        if (text == null) {
            return OptionalDouble.empty();
        }
        try {
            double value = Double.parseDouble(text);
            return value >= 0 ? OptionalDouble.of(value) : OptionalDouble.empty();
        } catch (NumberFormatException notNumeric) {
            return OptionalDouble.empty();
        }
    }
}
