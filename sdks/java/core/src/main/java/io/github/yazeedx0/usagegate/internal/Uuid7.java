package io.github.yazeedx0.usagegate.internal;

import java.security.SecureRandom;
import java.util.UUID;
import java.util.regex.Pattern;

/** The RFC 9562 UUIDs used as UsageGate identities. */
public final class Uuid7 {
    private static final SecureRandom RANDOM = new SecureRandom();
    private static final Pattern ANY = Pattern.compile("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}");
    private static final Pattern VERSION_7 =
            Pattern.compile("[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}");

    private Uuid7() {}

    /** Returns 48 bits of Unix milliseconds, the version, the variant and 74 random bits. */
    public static String next() {
        long high = System.currentTimeMillis() << 16 | 0x7000 | RANDOM.nextInt(1 << 12);
        long low = 1L << 63 | RANDOM.nextLong() >>> 2;
        return new UUID(high, low).toString();
    }

    /** Reports whether the text is a lower-case UUID of any version. */
    public static boolean isUuid(String text) {
        return ANY.matcher(text).matches();
    }

    /** Reports whether the text is a lower-case UUIDv7. */
    public static boolean isVersion7(String text) {
        return VERSION_7.matcher(text).matches();
    }
}
