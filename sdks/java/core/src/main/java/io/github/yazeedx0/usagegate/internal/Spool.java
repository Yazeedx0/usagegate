package io.github.yazeedx0.usagegate.internal;

import java.io.IOException;
import java.nio.file.DirectoryIteratorException;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.attribute.FileAttribute;
import java.nio.file.attribute.PosixFilePermission;
import java.nio.file.attribute.PosixFilePermissions;
import java.time.Clock;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import java.util.function.Consumer;
import org.jspecify.annotations.Nullable;

/**
 * The durable outbox of one client: its own file, plus the files of dead predecessors that it
 * adopted.
 */
public final class Spool {
    public static final long MIN_BYTES = 64L << 10;
    public static final long DEFAULT_BYTES = 1L << 30;

    static final FileAttribute<Set<PosixFilePermission>> OWNER_FILE =
            PosixFilePermissions.asFileAttribute(PosixFilePermissions.fromString("rw-------"));
    // The file formats of the SDKs differ, and each SDK must adopt only its own files.
    static final String SUBDIRECTORY = "java";

    private static final FileAttribute<Set<PosixFilePermission>> OWNER_DIRECTORY =
            PosixFilePermissions.asFileAttribute(PosixFilePermissions.fromString("rwx------"));
    private static final long ADOPT_INTERVAL_NANOS = TimeUnit.MINUTES.toNanos(1);

    private final Path directory;
    private final long maxBytes;
    private final Clock clock;
    private final Consumer<IOException> report;
    private final SpoolStore own;
    private final Shipper ownShipper;
    private final Shipper adoptedShipper;

    private final Object adoptedLock = new Object();
    private final List<SpoolStore> adopted = new ArrayList<>();
    private final Set<Path> reported = new HashSet<>();
    private long nextAdoptionNanos;

    private Spool(
            Path directory,
            long maxBytes,
            ServerConnection server,
            Clock clock,
            Consumer<IOException> report,
            SpoolStore own) {
        this.directory = directory;
        this.maxBytes = maxBytes;
        this.clock = clock;
        this.report = report;
        this.own = own;
        this.ownShipper = new Shipper(
                "usagegate-spool",
                server,
                new Shipper.Source() {
                    @Override
                    public List<SpoolStore> stores() {
                        return List.of(own);
                    }

                    @Override
                    public void drained(SpoolStore store) {}
                },
                report);
        this.adoptedShipper = new Shipper(
                "usagegate-spool-adopted",
                server,
                new Shipper.Source() {
                    @Override
                    public List<SpoolStore> stores() {
                        if (System.nanoTime() - nextAdoptionNanos >= 0) {
                            adopt();
                        }
                        synchronized (adoptedLock) {
                            return List.copyOf(adopted);
                        }
                    }

                    // Reservations that the dead process dispatched but did not settle stay on the
                    // server, which resolves them; nothing in the file can add to that.
                    @Override
                    public void drained(SpoolStore store) throws IOException {
                        synchronized (adoptedLock) {
                            adopted.remove(store);
                        }
                        store.close(true);
                    }
                },
                report);
    }

    /** Creates this client's spool, adopts the spools of dead predecessors and starts shipping. */
    public static Spool open(
            Path parent, long maxBytes, ServerConnection server, Clock clock, Consumer<IOException> report)
            throws IOException {
        requireSupportedSystem(System.getProperty("os.name", ""));
        Path directory = parent.resolve(SUBDIRECTORY);
        Files.createDirectories(directory, OWNER_DIRECTORY);
        // The real path identifies a locked file, whatever links lead to it.
        directory = directory.toRealPath();
        SpoolStore.syncDirectory(directory.getParent());
        String instance = "java-" + Uuid7.next();
        String warning = NetworkMounts.warning(directory);
        if (warning != null) {
            report.accept(new IOException(warning));
        }
        SpoolStore own = SpoolStore.create(directory.resolve(instance + SpoolStore.SUFFIX), instance, maxBytes);
        Spool spool = new Spool(directory, maxBytes, server, clock, report, own);
        spool.adopt();
        spool.ownShipper.start();
        spool.adoptedShipper.start();
        return spool;
    }

    /** The spool needs POSIX permissions and directories that can be flushed to the disk. */
    static void requireSupportedSystem(String name) throws IOException {
        if (!name.equals("Linux") && !name.equals("Mac OS X")) {
            throw new IOException("the durable spool supports Linux and macOS only, not " + name);
        }
    }

    /** Durably records a reservation id before the server may admit it. */
    public void track(String reservationId) throws IOException {
        own.track(reservationId);
    }

    /** Durably stores facts, in order, in one transaction. */
    public void append(Fact... facts) throws IOException {
        own.append(facts);
        ownShipper.notifyAppended();
    }

    /** Tells the shippers that the server answered an admission. */
    public void serverAnswered() {
        ownShipper.serverAnswered();
        adoptedShipper.serverAnswered();
    }

    /** Takes over the files of processes that no longer hold their lock. */
    private void adopt() {
        nextAdoptionNanos = System.nanoTime() + ADOPT_INTERVAL_NANOS;
        List<Path> paths = new ArrayList<>();
        try (DirectoryStream<Path> files =
                Files.newDirectoryStream(directory, file -> file.toString().endsWith(SpoolStore.SUFFIX))) {
            files.forEach(paths::add);
        } catch (IOException | DirectoryIteratorException e) {
            report.accept(new IOException("cannot look for spools to adopt: " + e, e));
        }
        for (Path path : paths) {
            try {
                adopt(path);
            } catch (IOException e) {
                if (reported.add(path)) {
                    report.accept(new IOException("spool " + path + " was not adopted: " + e.getMessage(), e));
                }
            }
        }
    }

    private void adopt(Path path) throws IOException {
        SpoolStore store;
        try {
            store = SpoolStore.adopt(path, maxBytes);
        } catch (NoSuchFileException retired) {
            SpoolStore.delete(path); // its lock file
            return;
        } catch (SpoolException e) {
            if (e.kind() == SpoolException.Kind.UNINITIALIZED) {
                SpoolStore.delete(path);
                return;
            }
            throw e;
        }
        if (store == null) {
            return; // its process is alive
        }
        try {
            store.releaseWaiting(clock.instant());
        } catch (IOException e) {
            store.close(false);
            throw e;
        }
        synchronized (adoptedLock) {
            adopted.add(store);
        }
    }

    /**
     * Waits until the server has acknowledged every fact stored so far, including adopted ones.
     *
     * @return false if the time ran out first
     */
    public boolean flush(Duration timeout) throws IOException, InterruptedException {
        long deadline = System.nanoTime() + timeout.toNanos();
        long target = own.highest();
        ownShipper.hurry();
        adoptedShipper.hurry();
        while (true) {
            boolean ownDone = own.acknowledged() >= target;
            boolean adoptedDone;
            synchronized (adoptedLock) {
                adoptedDone = adopted.isEmpty();
            }
            long left = deadline - System.nanoTime();
            if (ownDone && adoptedDone) {
                return true;
            }
            if (left <= 0) {
                return false;
            }
            // Short waits: the pass that finishes the work may end just before the wait begins.
            (ownDone ? adoptedShipper : ownShipper).awaitPass(Math.min(left, TimeUnit.MILLISECONDS.toNanos(50)));
        }
    }

    /**
     * Stops shipping and releases the files. Facts that remain are safe: the next process that uses
     * the directory adopts them.
     *
     * @return the number of facts that remain
     */
    public long close() throws IOException {
        ownShipper.stop();
        adoptedShipper.stop();
        SpoolStore.Counts counts = own.counts();
        long unshipped = counts.queued();
        own.close(counts.isEmpty());
        synchronized (adoptedLock) {
            for (SpoolStore store : adopted) {
                unshipped += store.counts().queued();
                store.close(false);
            }
            adopted.clear();
        }
        return unshipped;
    }

    /** Warns about mounts where locks and flushes may not hold what they promise. */
    static final class NetworkMounts {
        private static final Path MOUNTS = Path.of("/proc/self/mountinfo");
        private static final Set<String> NETWORK = Set.of(
                "nfs",
                "nfs4",
                "cifs",
                "smb3",
                "smbfs",
                "fuse.sshfs",
                "9p",
                "afs",
                "ceph",
                "glusterfs",
                "fuse.glusterfs");

        private NetworkMounts() {}

        static @Nullable String warning(Path directory) {
            try {
                return Files.exists(MOUNTS) ? warning(directory, Files.readAllLines(MOUNTS)) : null;
            } catch (IOException unreadable) {
                return null;
            }
        }

        static @Nullable String warning(Path directory, List<String> mounts) {
            Path longest = null;
            String type = "";
            for (String line : mounts) {
                int separator = line.indexOf(" - ");
                List<String> fields = List.of(line.split(" ", -1));
                if (separator < 0 || fields.size() < 5) {
                    continue;
                }
                Path point = Path.of(fields.get(4));
                if (directory.startsWith(point)
                        && (longest == null || point.getNameCount() >= longest.getNameCount())) {
                    longest = point;
                    String source = line.substring(separator + 3);
                    type = source.substring(0, Math.max(0, source.indexOf(' ')));
                }
            }
            return NETWORK.contains(type)
                    ? "the spool directory is on a " + type
                            + " mount; locks and durable writes are only guaranteed on local disks"
                    : null;
        }
    }
}
