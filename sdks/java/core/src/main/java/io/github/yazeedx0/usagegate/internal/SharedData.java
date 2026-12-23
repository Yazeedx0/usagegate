package io.github.yazeedx0.usagegate.internal;

import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;

/** The data that all UsageGate SDKs share. {@code scripts/sync_data.sh} refreshes it. */
public final class SharedData {
    private SharedData() {}

    public static byte[] nonBillableRegistry() {
        String name = "non_billable_registry.json";
        try (InputStream content = SharedData.class.getResourceAsStream(name)) {
            if (content == null) {
                throw new IOException("the UsageGate jar lacks its resource " + name);
            }
            return content.readAllBytes();
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }
}
