package io.github.yazeedx0.usagegate.internal;

import java.io.IOException;
import java.nio.channels.FileChannel;
import java.nio.channels.FileLock;
import java.nio.channels.OverlappingFileLockException;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.util.Properties;
import java.util.Set;
import org.jspecify.annotations.Nullable;

/**
 * The exclusive advisory lock of a spool file. The kernel releases it when the process dies, which
 * is what lets a successor adopt the spool.
 *
 * <p>These are POSIX locks: a process loses one as soon as it closes any descriptor of the file. So
 * nothing in this JVM may even open a lock file that the JVM holds. The register of held locks is
 * in the system properties, because the class can be loaded by several class loaders.
 */
final class SpoolLock implements AutoCloseable {
    private static final Properties HELD = System.getProperties();

    private final String key;
    private final FileChannel channel;

    private SpoolLock(String key, FileChannel channel) {
        this.key = key;
        this.channel = channel;
    }

    /** Takes the lock, or returns null if a live process, possibly this one, holds it. */
    static @Nullable SpoolLock tryAcquire(Path path) throws IOException {
        String key = "io.github.yazeedx0.usagegate.lock:" + path;
        if (HELD.putIfAbsent(key, "held") != null) {
            return null;
        }
        FileChannel channel = null;
        try {
            channel = FileChannel.open(
                    path, Set.of(StandardOpenOption.CREATE, StandardOpenOption.WRITE), Spool.OWNER_FILE);
            FileLock lock = channel.tryLock();
            if (lock != null) {
                SpoolLock held = new SpoolLock(key, channel);
                channel = null;
                key = null;
                return held;
            }
            return null;
        } catch (OverlappingFileLockException heldByThisProcess) {
            return null;
        } finally {
            if (channel != null) {
                channel.close();
            }
            if (key != null) {
                HELD.remove(key);
            }
        }
    }

    @Override
    public void close() throws IOException {
        try {
            channel.close();
        } finally {
            HELD.remove(key);
        }
    }
}
