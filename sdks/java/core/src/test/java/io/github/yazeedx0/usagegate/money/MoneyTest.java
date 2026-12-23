package io.github.yazeedx0.usagegate.money;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.math.BigInteger;
import java.util.List;
import java.util.Random;
import org.junit.jupiter.api.Test;

class MoneyTest {
    /** Rounds half to even with integers alone. */
    private static BigInteger halfEven(BigInteger value, BigInteger divisor) {
        BigInteger[] parts = value.abs().divideAndRemainder(divisor);
        int half = parts[1].shiftLeft(1).compareTo(divisor);
        BigInteger rounded = half > 0 || (half == 0 && parts[0].testBit(0)) ? parts[0].add(BigInteger.ONE) : parts[0];
        return value.signum() < 0 ? rounded.negate() : rounded;
    }

    @Test
    void roundingAgreesWithIntegerArithmetic() {
        Random random = new Random(7); // fixed, so that a failure can be repeated
        for (int i = 0; i < 20_000; i++) {
            // One digit more than a nano-USD has makes ties common.
            BigInteger value = BigInteger.valueOf(random.nextLong() >> random.nextInt(60));
            assertEquals(
                    halfEven(value, BigInteger.TEN).longValueExact(), Money.fromUsd(value + "e-10"), value::toString);
            int places = random.nextInt(10);
            BigInteger shown = halfEven(value, BigInteger.TEN.pow(9 - places));
            String digits = Money.format(value.longValueExact(), places).replaceAll("[$.]", "");
            assertEquals(shown, new BigInteger(digits), value::toString);
        }
    }

    @Test
    void amountsOutsideTheRangeAreRefused() {
        assertEquals(Long.MAX_VALUE, Money.fromUsd("9223372036.854775807"));
        assertEquals(Long.MIN_VALUE, Money.fromUsd("-9223372036.854775808"));
        assertThrows(ArithmeticException.class, () -> Money.fromUsd("9223372036.8547758075"));
        assertThrows(ArithmeticException.class, () -> Money.fromUsd("1e400"));
        assertThrows(ArithmeticException.class, () -> Money.sum(Long.MAX_VALUE, 1));
        assertEquals(Long.MAX_VALUE, Money.sum(Long.MAX_VALUE, 1, -1));
    }

    @Test
    void onlyDecimalLiteralsAreAmounts() {
        assertEquals(1_500_000_000L, Money.fromUsd("+1.5"));
        assertEquals(500_000_000L, Money.fromUsd(".5"));
        assertEquals(0, Money.fromUsd("1e-400"));
        for (String text :
                List.of("NaN", "Infinity", "", " 1", "1_000", "1,5", "0x1", "1e401", "1e99999", "1".repeat(257))) {
            assertThrows(NumberFormatException.class, () -> Money.fromUsd(text), text);
        }
    }
}
