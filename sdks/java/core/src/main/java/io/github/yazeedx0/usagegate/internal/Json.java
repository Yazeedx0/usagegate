package io.github.yazeedx0.usagegate.internal;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Comparator;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.jspecify.annotations.Nullable;

/**
 * A small strict JSON reader and writer.
 *
 * <p>General JSON libraries lose what UsageGate depends on: exact numbers, code point key order
 * and the exact byte size of what is sent. Values are {@code null}, {@link Boolean}, {@link
 * String}, {@link JsonNumber}, {@link List} and {@link Map}; the writer also takes {@link Integer}
 * and {@link Long}.
 */
public final class Json {
    /** Orders strings by code point, as UTF-8 bytes compare. {@code String} compares UTF-16. */
    public static final Comparator<String> CODE_POINTS = Json::compareCodePoints;

    private static final int MAX_DEPTH = 512;
    private static final char REPLACEMENT = '\uFFFD';

    private Json() {}

    /** Parses one document. Duplicate object keys are refused: readers disagree on which one counts. */
    public static @Nullable Object parse(byte[] utf8) {
        return parse(new String(utf8, StandardCharsets.UTF_8));
    }

    public static @Nullable Object parse(String text) {
        Reader reader = new Reader(text);
        Object value = reader.value(0);
        reader.space();
        if (reader.at < text.length()) {
            throw reader.error("unexpected data after the JSON document");
        }
        return value;
    }

    public static Map<String, @Nullable Object> parseObject(byte[] utf8) {
        return parseObject(new String(utf8, StandardCharsets.UTF_8));
    }

    public static Map<String, @Nullable Object> parseObject(String text) {
        Map<String, @Nullable Object> object = object(parse(text));
        if (object == null) {
            throw new JsonException("expected a JSON object");
        }
        return object;
    }

    /** Returns the value as an object, or null if it is anything else. */
    @SuppressWarnings("unchecked") // parse() and the callers only build maps with string keys
    public static @Nullable Map<String, @Nullable Object> object(@Nullable Object value) {
        return value instanceof Map<?, ?> map ? (Map<String, @Nullable Object>) map : null;
    }

    /** Returns the value as a list, or null if it is anything else. */
    @SuppressWarnings("unchecked")
    public static @Nullable List<@Nullable Object> list(@Nullable Object value) {
        return value instanceof List<?> list ? (List<@Nullable Object>) list : null;
    }

    /**
     * Writes the form that UsageGate hashes: sorted keys, no whitespace, minimal escapes. Only
     * 64-bit integers are accepted as numbers.
     */
    public static String canonical(@Nullable Object value) {
        StringBuilder out = new StringBuilder();
        write(out, value, true, 0);
        return out.toString();
    }

    /** Writes a value without whitespace, in its own key order and with its original numbers. */
    public static String compact(@Nullable Object value) {
        StringBuilder out = new StringBuilder();
        write(out, value, false, 0);
        return out.toString();
    }

    /** Returns the lower-case SHA-256 digest of the canonical form. */
    public static String digest(@Nullable Object value) {
        try {
            MessageDigest sha256 = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(sha256.digest(canonical(value).getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException impossible) { // every Java platform has SHA-256
            throw new IllegalStateException(impossible);
        }
    }

    private static int compareCodePoints(String a, String b) {
        int shared = Math.min(a.length(), b.length());
        for (int i = 0; i < shared; i++) {
            char x = a.charAt(i);
            char y = b.charAt(i);
            if (x != y) {
                // A surrogate stands for a code point above every other UTF-16 unit.
                boolean xHigh = Character.isSurrogate(x);
                return xHigh == Character.isSurrogate(y) ? Character.compare(x, y) : xHigh ? 1 : -1;
            }
        }
        return Integer.compare(a.length(), b.length());
    }

    private static void write(StringBuilder out, @Nullable Object value, boolean canonical, int depth) {
        if (depth > MAX_DEPTH) {
            throw new JsonException("nesting too deep");
        }
        if (value == null || value instanceof Boolean || value instanceof Integer || value instanceof Long) {
            out.append(value);
        } else if (value instanceof String text) {
            writeString(out, text);
        } else if (value instanceof JsonNumber number) {
            if (canonical && number.toLong().isEmpty()) {
                throw new JsonException("canonical JSON holds 64-bit integers only");
            }
            out.append(number.text());
        } else if (value instanceof Collection<?> items) {
            out.append('[');
            String separator = "";
            for (Object item : items) {
                out.append(separator);
                write(out, item, canonical, depth + 1);
                separator = ",";
            }
            out.append(']');
        } else if (value instanceof Map<?, ?>) {
            Map<String, @Nullable Object> map = Objects.requireNonNull(object(value));
            Collection<String> keys = map.keySet();
            if (canonical) {
                keys = new ArrayList<>(keys);
                ((List<String>) keys).sort(CODE_POINTS);
            }
            out.append('{');
            String separator = "";
            for (String key : keys) {
                out.append(separator);
                writeString(out, key);
                out.append(':');
                write(out, map.get(key), canonical, depth + 1);
                separator = ",";
            }
            out.append('}');
        } else {
            throw new JsonException("unsupported type " + value.getClass().getName());
        }
    }

    private static void writeString(StringBuilder out, String text) {
        out.append('"');
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            switch (c) {
                case '"', '\\' -> out.append('\\').append(c);
                case '\n' -> out.append("\\n");
                case '\r' -> out.append("\\r");
                case '\t' -> out.append("\\t");
                case '\b' -> out.append("\\b");
                case '\f' -> out.append("\\f");
                default -> {
                    if (c < 0x20) {
                        out.append("\\u00").append(HexFormat.of().toHexDigits((byte) c));
                    } else if (Character.isHighSurrogate(c)
                            && i + 1 < text.length()
                            && Character.isLowSurrogate(text.charAt(i + 1))) {
                        out.append(c).append(text.charAt(++i));
                    } else {
                        out.append(Character.isSurrogate(c) ? REPLACEMENT : c);
                    }
                }
            }
        }
        out.append('"');
    }

    private static final class Reader {
        private final String text;
        private int at;

        Reader(String text) {
            this.text = text;
        }

        JsonException error(String message) {
            return new JsonException(message + " at character " + at);
        }

        void space() {
            while (at < text.length() && " \t\r\n".indexOf(text.charAt(at)) >= 0) {
                at++;
            }
        }

        private char peek() {
            return at < text.length() ? text.charAt(at) : '\0';
        }

        private boolean take(char wanted) {
            if (peek() != wanted) {
                return false;
            }
            at++;
            return true;
        }

        private void expect(char wanted) {
            if (!take(wanted)) {
                throw error("expected '" + wanted + "'");
            }
        }

        @Nullable
        Object value(int depth) {
            if (depth > MAX_DEPTH) {
                throw error("nesting too deep");
            }
            space();
            return switch (peek()) {
                case '{' -> object(depth);
                case '[' -> list(depth);
                case '"' -> string();
                case 't' -> literal("true", true);
                case 'f' -> literal("false", false);
                case 'n' -> literal("null", null);
                default -> number();
            };
        }

        private @Nullable Object literal(String word, @Nullable Object value) {
            if (!text.startsWith(word, at)) {
                throw error("unexpected character");
            }
            at += word.length();
            return value;
        }

        private Map<String, @Nullable Object> object(int depth) {
            expect('{');
            Map<String, @Nullable Object> result = new LinkedHashMap<>();
            space();
            if (take('}')) {
                return result;
            }
            do {
                space();
                String key = string();
                space();
                expect(':');
                Object value = value(depth + 1);
                if (result.containsKey(key)) {
                    throw error("duplicate object key");
                }
                result.put(key, value);
                space();
            } while (take(','));
            expect('}');
            return result;
        }

        private List<@Nullable Object> list(int depth) {
            expect('[');
            List<@Nullable Object> result = new ArrayList<>();
            space();
            if (take(']')) {
                return result;
            }
            do {
                result.add(value(depth + 1));
                space();
            } while (take(','));
            expect(']');
            return result;
        }

        private String string() {
            expect('"');
            StringBuilder out = new StringBuilder();
            while (true) {
                if (at >= text.length()) {
                    throw error("unterminated string");
                }
                char c = text.charAt(at++);
                if (c == '"') {
                    return out.toString();
                }
                if (c < 0x20) {
                    throw error("control character in a string");
                }
                char unit = c == '\\' ? escape() : c;
                if (!Character.isSurrogate(unit)) {
                    out.append(unit);
                } else if (Character.isHighSurrogate(unit) && lowSurrogateFollows()) {
                    char low = text.charAt(at++);
                    out.append(unit).append(low == '\\' ? escape() : low);
                } else {
                    out.append(REPLACEMENT);
                }
            }
        }

        private boolean lowSurrogateFollows() {
            if (Character.isLowSurrogate(peek())) {
                return true;
            }
            if (!text.startsWith("\\u", at) || at + 6 > text.length()) {
                return false;
            }
            int start = at;
            at++;
            char unit = escape();
            at = start;
            return Character.isLowSurrogate(unit);
        }

        private char escape() {
            char kind = peek();
            at++;
            return switch (kind) {
                case '"', '\\', '/' -> kind;
                case 'n' -> '\n';
                case 'r' -> '\r';
                case 't' -> '\t';
                case 'b' -> '\b';
                case 'f' -> '\f';
                case 'u' -> {
                    int unit = 0;
                    for (int i = 0; i < 4; i++) {
                        char digit = peek();
                        if (!HexFormat.isHexDigit(digit)) {
                            throw error("bad unicode escape");
                        }
                        unit = unit << 4 | HexFormat.fromHexDigit(digit);
                        at++;
                    }
                    yield (char) unit;
                }
                default -> throw error("bad escape");
            };
        }

        private JsonNumber number() {
            int start = at;
            take('-');
            if (!take('0')) {
                digits();
            }
            if (take('.')) {
                digits();
            }
            if (peek() == 'e' || peek() == 'E') {
                at++;
                if (peek() == '+' || peek() == '-') {
                    at++;
                }
                digits();
            }
            return new JsonNumber(text.substring(start, at));
        }

        private void digits() {
            if (peek() < '0' || peek() > '9') {
                throw error("unexpected character");
            }
            while (peek() >= '0' && peek() <= '9') {
                at++;
            }
        }
    }
}
