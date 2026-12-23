package io.github.yazeedx0.usagegate.usage;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import io.github.yazeedx0.usagegate.internal.Texts;
import java.math.BigInteger;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.OptionalLong;
import java.util.Set;
import java.util.regex.Pattern;
import org.jspecify.annotations.Nullable;

/**
 * Copies the provider's usage object and leaves out everything that could be content: names must
 * look like identifiers, and text survives only as a short identifier in the few fields that decide
 * a price. The server applies the same rules to check a report.
 */
final class Projection {
    /** The object is not one of a plausible size. */
    static final class UnreadableException extends Exception {
        private static final long serialVersionUID = 1L;

        UnreadableException(String message) {
            super(message);
        }
    }

    private static final int MAX_DEPTH = 4;
    private static final int MAX_ENTRIES = 128;
    private static final Set<String> LABELS = Set.of(
            "service_tier", "serviceTier", "traffic_type", "trafficType", "speed", "inference_geo", "modality", "type");
    private static final Pattern NAME = Pattern.compile("[A-Za-z][A-Za-z0-9_]{0,63}");
    private static final Pattern DECIMAL = Pattern.compile("-?[0-9]{1,64}(\\.[0-9]{1,64})?([eE][+-]?[0-9]{1,3})?");
    private static final int MAX_INTEGER_DIGITS = 64;

    private int left = MAX_ENTRIES;

    private Projection() {}

    static Map<String, @Nullable Object> of(@Nullable Object usage) throws UnreadableException {
        Map<String, @Nullable Object> object = Json.object(usage);
        if (object == null) {
            throw new UnreadableException("usage is not an object");
        }
        Projection projection = new Projection();
        projection.enter(0);
        return projection.object(object, 0);
    }

    /** Replaces the counters that a later event reports, because they are cumulative. */
    static Map<String, @Nullable Object> merge(
            Map<String, @Nullable Object> earlier, Map<String, @Nullable Object> later) throws UnreadableException {
        Map<String, @Nullable Object> merged = new LinkedHashMap<>(earlier);
        merged.putAll(later);
        if (entries(merged) > MAX_ENTRIES) {
            throw new UnreadableException("usage is too large");
        }
        return Collections.unmodifiableMap(merged);
    }

    private static int entries(@Nullable Object value) {
        List<@Nullable Object> list = Json.list(value);
        Map<String, @Nullable Object> object = Json.object(value);
        int count = 1;
        for (Object item : list != null ? list : object != null ? object.values() : List.of()) {
            count += entries(item);
        }
        return count;
    }

    private void enter(int depth) throws UnreadableException {
        if (--left < 0 || depth > MAX_DEPTH) {
            throw new UnreadableException("usage is too large");
        }
    }

    private @Nullable Object value(@Nullable Object value, String name, int depth) throws UnreadableException {
        enter(depth);
        Map<String, @Nullable Object> object = Json.object(value);
        if (object != null) {
            return object(object, depth);
        }
        List<@Nullable Object> list = Json.list(value);
        if (list != null) {
            List<@Nullable Object> kept = new ArrayList<>();
            for (Object item : list) {
                kept.add(value(item, name, depth + 1));
            }
            return Collections.unmodifiableList(kept);
        }
        if (value instanceof JsonNumber number) {
            return number(number, LABELS.contains(name));
        }
        if (value instanceof String) {
            String label = LABELS.contains(name) ? Texts.label(value) : null;
            return label == null ? "" : label;
        }
        return value; // null or a boolean
    }

    private Map<String, @Nullable Object> object(Map<String, @Nullable Object> object, int depth)
            throws UnreadableException {
        Map<String, @Nullable Object> kept = new LinkedHashMap<>();
        for (Map.Entry<String, @Nullable Object> entry : object.entrySet()) {
            Object value = value(entry.getValue(), entry.getKey(), depth + 1);
            if (value == null) {
                continue;
            }
            if (NAME.matcher(entry.getKey()).matches()) {
                kept.put(entry.getKey(), value);
            } else if (isPositive(value)) {
                kept.put(Texts.UNRECOGNIZED, 1L);
            }
        }
        return Collections.unmodifiableMap(kept);
    }

    /** Keeps 64-bit integers. Other numbers become decimal text, so that no language rounds them. */
    private static Object number(JsonNumber number, boolean label) {
        OptionalLong integer = number.toLong();
        if (integer.isPresent() && integer.getAsLong() != Long.MIN_VALUE) {
            return integer.getAsLong();
        }
        String text = number.text();
        if (number.isOversizedInteger()) {
            BigInteger value = new BigInteger(text);
            text = value.abs().toString().length() <= MAX_INTEGER_DIGITS ? value.toString() : "";
        } else if (!DECIMAL.matcher(text).matches()) {
            text = "";
        }
        // In a field for identifiers the server reads any text as one.
        return label && !text.isEmpty() && !Texts.isToken(text) ? Texts.UNRECOGNIZED : text;
    }

    /** Reports whether a projected value contains a number above zero. */
    private static boolean isPositive(@Nullable Object value) {
        if (value instanceof Map<?, ?> object) {
            return object.values().stream().anyMatch(Projection::isPositive);
        }
        if (value instanceof String text) {
            return DECIMAL.matcher(text).matches() && new JsonNumber(text).isPositive();
        }
        return value instanceof Long number && number > 0;
    }
}
