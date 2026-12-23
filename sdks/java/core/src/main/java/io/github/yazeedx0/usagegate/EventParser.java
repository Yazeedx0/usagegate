package io.github.yazeedx0.usagegate;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.function.Consumer;

/**
 * Splits a server-sent event stream into the data of its events. It holds one event at a time, and
 * only up to a limit: a larger event still reaches the caller, but its usage counts as unknown.
 */
final class EventParser {
    static final int MAX_EVENT_BYTES = 32 << 20;

    private static final byte[] BYTE_ORDER_MARK = {(byte) 0xEF, (byte) 0xBB, (byte) 0xBF};
    private static final byte[] DATA = "data".getBytes(StandardCharsets.US_ASCII);
    private static final byte[] DONE = "[DONE]".getBytes(StandardCharsets.US_ASCII);

    private final Consumer<byte[]> onEvent;
    private final Runnable onOversized;
    private final int maxBytes;

    private ByteArrayOutputStream line = new ByteArrayOutputStream();
    private ByteArrayOutputStream data = new ByteArrayOutputStream();
    private boolean started; // the byte order mark was handled
    private boolean lastWasReturn; // a line feed directly after a carriage return ends no line
    private boolean lineHasContent;
    private boolean hasData;
    private boolean skipping; // the current event is too large

    EventParser(Consumer<byte[]> onEvent, Runnable onOversized) {
        this(onEvent, onOversized, MAX_EVENT_BYTES);
    }

    EventParser(Consumer<byte[]> onEvent, Runnable onOversized, int maxBytes) {
        this.onEvent = onEvent;
        this.onOversized = onOversized;
        this.maxBytes = maxBytes;
    }

    void write(byte[] chunk, int offset, int count) {
        int end = offset + count;
        int start = offset;
        for (int i = offset; i < end; i++) {
            byte b = chunk[i];
            if (b == '\n' && lastWasReturn && i == start) {
                lastWasReturn = false;
                start = i + 1;
                continue;
            }
            lastWasReturn = false;
            if (b == '\n' || b == '\r') {
                keep(chunk, start, i - start);
                endLine();
                lastWasReturn = b == '\r';
                start = i + 1;
            }
        }
        keep(chunk, start, end - start);
    }

    private void keep(byte[] chunk, int offset, int count) {
        if (count == 0) {
            return;
        }
        lineHasContent = true;
        if (skipping || line.size() + data.size() + count > maxBytes) {
            skipping = true;
            line = new ByteArrayOutputStream();
            data = new ByteArrayOutputStream();
            return;
        }
        line.write(chunk, offset, count);
    }

    private void endLine() {
        byte[] content = line.toByteArray();
        boolean empty = !lineHasContent;
        line.reset();
        lineHasContent = false;
        int from = 0;
        if (!started) {
            started = true;
            if (startsWith(content, BYTE_ORDER_MARK)) {
                from = BYTE_ORDER_MARK.length;
                empty = content.length == from;
            }
        }
        if (empty) {
            dispatch();
            return;
        }
        if (skipping) {
            return;
        }
        int colon = from;
        while (colon < content.length && content[colon] != ':') {
            colon++;
        }
        if (!Arrays.equals(content, from, colon, DATA, 0, DATA.length)) {
            return;
        }
        int value = Math.min(colon + 1, content.length);
        if (value < content.length && content[value] == ' ') {
            value++;
        }
        if (hasData) {
            data.write('\n');
        }
        data.write(content, value, content.length - value);
        hasData = true;
    }

    private static boolean startsWith(byte[] content, byte[] prefix) {
        return content.length >= prefix.length && Arrays.equals(content, 0, prefix.length, prefix, 0, prefix.length);
    }

    private void dispatch() {
        if (skipping) {
            onOversized.run();
        } else if (hasData) {
            byte[] event = data.toByteArray();
            if (!Arrays.equals(event, DONE)) {
                onEvent.accept(event);
            }
        }
        data.reset();
        hasData = false;
        skipping = false;
    }

    /** Handles the last event of a stream that ends without a blank line. */
    void end() {
        if (lineHasContent) {
            endLine();
        }
        dispatch();
    }
}
