package io.github.yazeedx0.usagegate.internal;

import java.util.OptionalLong;

/**
 * A JSON number with its original digits, so that no integer passes through floating point.
 *
 * @param text the literal
 */
public record JsonNumber(String text) {
    /** Returns the value if the literal is a 64-bit integer without fraction or exponent. */
    public OptionalLong toLong() {
        try {
            return OptionalLong.of(Long.parseLong(text));
        } catch (NumberFormatException notInt64) {
            return OptionalLong.empty();
        }
    }

    /** Reports whether the literal is an integer that is too large for 64 bits. */
    public boolean isOversizedInteger() {
        return toLong().isEmpty() && text.chars().allMatch(c -> (c >= '0' && c <= '9') || c == '-');
    }

    /** Reports whether the value is greater than zero, whatever its size. */
    public boolean isPositive() {
        return !text.startsWith("-")
                && text.chars().takeWhile(c -> c != 'e' && c != 'E').anyMatch(c -> c >= '1' && c <= '9');
    }
}
