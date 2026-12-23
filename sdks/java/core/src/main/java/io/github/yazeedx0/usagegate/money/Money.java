package io.github.yazeedx0.usagegate.money;

import java.math.BigDecimal;
import java.math.BigInteger;
import java.math.RoundingMode;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Rounding, conversion and overflow-checked sums of nano-USD amounts (1 USD = 10^9 nano-USD).
 *
 * <p>Amounts are {@code long}. Binary floating point is never used, and an amount outside the
 * {@code long} range is an {@link ArithmeticException}, never a wrapped value.
 */
public final class Money {
    /** The number of nano-USD in one US dollar. */
    public static final long NANOS_PER_USD = 1_000_000_000L;

    /** The largest admissible bound (one billion USD), as enforced by the server. */
    public static final long MAX_BOUND_NANO = 1_000_000_000_000_000_000L;

    private static final int SCALE = 9; // decimal places of one nano-USD
    private static final int MAX_LITERAL = 256;
    private static final int MAX_EXPONENT = 400;
    private static final Pattern LITERAL =
            Pattern.compile("[+-]?(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)(?:[eE]([+-]?[0-9]{1,4}))?");

    private Money() {}

    /**
     * Converts a decimal USD literal to nano-USD, rounding half to even.
     *
     * @param usd a decimal literal such as {@code "0.25"}
     * @return the amount in nano-USD
     * @throws NumberFormatException if the text is not a finite decimal literal
     * @throws ArithmeticException if the result does not fit in a {@code long}
     */
    public static long fromUsd(String usd) {
        Matcher literal = LITERAL.matcher(usd);
        // The limits keep a short text from expanding into a number of any size.
        if (usd.length() > MAX_LITERAL
                || !literal.matches()
                || (literal.group(1) != null && Math.abs(Integer.parseInt(literal.group(1))) > MAX_EXPONENT)) {
            throw new NumberFormatException("not a finite decimal literal");
        }
        return toLong(
                new BigDecimal(usd).setScale(SCALE, RoundingMode.HALF_EVEN).unscaledValue());
    }

    /**
     * Adds amounts.
     *
     * @param amounts the amounts in nano-USD
     * @return their sum
     * @throws ArithmeticException if the sum does not fit in a {@code long}
     */
    public static long sum(long... amounts) {
        BigInteger total = BigInteger.ZERO;
        for (long amount : amounts) {
            total = total.add(BigInteger.valueOf(amount));
        }
        return toLong(total);
    }

    /**
     * Writes an amount for display, rounding half to even. It is not for calculations.
     *
     * @param nano the amount in nano-USD
     * @param places the number of decimal places, 0 to 9
     * @return text such as {@code $0.0448}
     */
    public static String format(long nano, int places) {
        int digits = Math.min(Math.max(places, 0), SCALE);
        BigDecimal rounded = BigDecimal.valueOf(nano, SCALE).setScale(digits, RoundingMode.HALF_EVEN);
        return (rounded.signum() < 0 ? "-$" : "$") + rounded.abs().toPlainString();
    }

    private static long toLong(BigInteger value) {
        if (value.bitLength() > 63) {
            throw new ArithmeticException("amount outside the 64-bit nano-USD range: " + value);
        }
        return value.longValue();
    }
}
