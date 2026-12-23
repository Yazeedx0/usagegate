package io.github.yazeedx0.usagegate.internal;

import java.nio.charset.StandardCharsets;
import java.util.regex.Pattern;
import org.jspecify.annotations.Nullable;

/** The limits that the server puts on names, tags and ids. */
public final class Texts {
    /** The longest name of a provider, API or model. */
    public static final int MAX_NAME = 256;

    /** Stands for text that is not an identifier. It matches no price. */
    public static final String UNRECOGNIZED = "unrecognized";

    private static final Pattern TOKEN = Pattern.compile("[A-Za-z0-9][A-Za-z0-9._-]{0,63}");

    private Texts() {}

    public static boolean isValid(String text, int maxLength) {
        return !text.isEmpty()
                && text.codePointCount(0, text.length()) <= maxLength
                && text.indexOf('\0') < 0
                && StandardCharsets.UTF_8.newEncoder().canEncode(text);
    }

    public static void require(String what, String text, int maxLength) {
        if (!isValid(text, maxLength)) {
            throw new IllegalArgumentException(
                    what + " needs 1 to " + maxLength + " characters, without NUL and unpaired surrogates");
        }
    }

    /** Makes provider-supplied text storable: without NUL, at most 256 characters. */
    public static String clip(@Nullable String text) {
        if (text == null) {
            return "";
        }
        String clean = text.replace("\0", "");
        return clean.codePointCount(0, clean.length()) <= MAX_NAME
                ? clean
                : clean.substring(0, clean.offsetByCodePoints(0, MAX_NAME));
    }

    /** Reports whether text is a short identifier. Everything else could be content. */
    public static boolean isToken(@Nullable Object value) {
        return value instanceof String text && TOKEN.matcher(text).matches();
    }

    /** Returns the text of a price-relevant field if it is an identifier, or else a marker. */
    public static @Nullable String label(@Nullable Object value) {
        if (!(value instanceof String text) || text.isEmpty()) {
            return null;
        }
        return isToken(text) ? text : UNRECOGNIZED;
    }
}
