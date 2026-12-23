package io.github.yazeedx0.usagegate;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import org.jspecify.annotations.Nullable;

/** Serves content that was already read, and then the rest of its source or the error that ended it. */
final class ReplayBody extends InputStream {
    private final byte[] content;
    private final @Nullable IOException problem;
    private final InputStream source;
    private int at;

    private ReplayBody(byte[] content, @Nullable IOException problem, InputStream source) {
        this.content = content;
        this.problem = problem;
        this.source = source;
    }

    /** Reads up to {@code limit} bytes of the source. An error is kept for the reader. */
    static ReplayBody read(InputStream source, int limit) {
        ByteArrayOutputStream content = new ByteArrayOutputStream();
        byte[] buffer = new byte[8192];
        IOException problem = null;
        try {
            while (content.size() < limit) {
                int count = source.read(buffer, 0, Math.min(buffer.length, limit - content.size()));
                if (count < 0) {
                    break;
                }
                content.write(buffer, 0, count);
            }
        } catch (IOException e) {
            problem = e;
        }
        return new ReplayBody(content.toByteArray(), problem, source);
    }

    /** Returns the content that was read ahead. */
    byte[] content() {
        return content;
    }

    /** Returns the error that ended the source early, if any. */
    @Nullable
    IOException problem() {
        return problem;
    }

    @Override
    public int read() throws IOException {
        byte[] one = new byte[1];
        return read(one, 0, 1) < 0 ? -1 : one[0] & 0xFF;
    }

    @Override
    public int read(byte[] target, int offset, int length) throws IOException {
        if (length == 0) {
            return 0;
        }
        if (at < content.length) {
            int count = Math.min(length, content.length - at);
            System.arraycopy(content, at, target, offset, count);
            at += count;
            return count;
        }
        if (problem != null) {
            throw problem;
        }
        return source.read(target, offset, length);
    }

    @Override
    public int available() {
        return content.length - at;
    }

    @Override
    public void close() throws IOException {
        source.close();
    }
}
