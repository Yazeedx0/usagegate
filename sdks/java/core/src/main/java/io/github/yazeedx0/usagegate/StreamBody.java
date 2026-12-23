package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.usage.UsageReport;
import io.github.yazeedx0.usagegate.usage.UsageStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.Consumer;
import org.jspecify.annotations.Nullable;

/**
 * Passes a server-sent event stream through, unbuffered, and reads the usage on the way. It settles
 * the call exactly once: at the end of the stream, at a read error, or when it is closed.
 */
final class StreamBody extends InputStream {
    private final InputStream source;
    private final UsageStream usage;
    private final @Nullable EventParser parser;
    private final Consumer<UsageReport> settle;

    private final ReentrantLock lock = new ReentrantLock(); // one thread may close while another reads
    private boolean settled;

    /**
     * @param readable whether the bytes are events; compressed ones are passed through unread
     * @param settle receives what the provider reported
     */
    StreamBody(InputStream source, UsageStream usage, boolean readable, Consumer<UsageReport> settle) {
        this.source = source;
        this.usage = usage;
        this.parser = readable ? new EventParser(usage::feed, usage::drop) : null;
        if (!readable) {
            usage.drop();
        }
        this.settle = settle;
    }

    @Override
    public int read() throws IOException {
        byte[] one = new byte[1];
        return read(one, 0, 1) < 0 ? -1 : one[0] & 0xFF;
    }

    @Override
    public int read(byte[] target, int offset, int length) throws IOException {
        int count;
        try {
            count = source.read(target, offset, length);
        } catch (IOException | RuntimeException e) {
            settle(true);
            throw e;
        }
        if (count < 0) {
            settle(false);
        } else {
            observe(target, offset, count);
        }
        return count;
    }

    private void observe(byte[] data, int offset, int count) {
        lock.lock();
        try {
            if (!settled && parser != null) {
                parser.write(data, offset, count);
            }
        } finally {
            lock.unlock();
        }
    }

    private void settle(boolean interrupted) {
        lock.lock();
        try {
            if (settled) {
                return;
            }
            settled = true;
            if (parser != null && !interrupted) {
                parser.end();
            }
            settle.accept(usage.finish(interrupted));
        } finally {
            lock.unlock();
        }
    }

    @Override
    public int available() throws IOException {
        return source.available();
    }

    @Override
    public void close() throws IOException {
        try {
            source.close();
        } finally {
            settle(true);
        }
    }
}
