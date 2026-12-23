package io.github.yazeedx0.usagegate.internal;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.locks.Condition;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import java.util.zip.GZIPOutputStream;
import org.jspecify.annotations.Nullable;

/**
 * Ships stored facts to {@code POST /v1/ingest} until the server acknowledges them, at least once.
 *
 * <p>After failures it waits up to {@link #MAX_BACKOFF_MILLIS}. Until facts arrive the server holds
 * too much, so the wait ends early when there is a reason to expect success: see {@link #hurry} and
 * {@link #serverAnswered}.
 */
final class Shipper {
    static final long IDLE_MILLIS = 500;
    static final long MAX_BACKOFF_MILLIS = 60_000;
    static final long EARLY_RETRY_MILLIS = 5_000;
    private static final long MAX_RETRY_AFTER_SECONDS = 3600;
    private static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(30);
    private static final int MAX_REPLY = 64 << 10;

    /** Where the facts come from. */
    interface Source {
        /** Returns the stores of the next pass. */
        List<SpoolStore> stores();

        /** Called when a store had nothing left to ship. */
        void drained(SpoolStore store) throws IOException;
    }

    /** The server refused a batch. */
    private static final class RefusedException extends IOException {
        private static final long serialVersionUID = 1L;
        private final long retryAfterSeconds;

        RefusedException(int status, long retryAfterSeconds) {
            super("ingest answered HTTP " + status);
            this.retryAfterSeconds = retryAfterSeconds;
        }
    }

    private final ServerConnection server;
    private final Source source;
    private final Consumer<IOException> report;
    private final Thread thread;

    private final ReentrantLock lock = new ReentrantLock();
    private final Condition changed = lock.newCondition();
    private boolean woken;
    private boolean failing;
    private boolean stopping;
    private long delayMillis = IDLE_MILLIS;
    private long triedNanos;
    private long passes;

    Shipper(String name, ServerConnection server, Source source, Consumer<IOException> report) {
        this.server = server;
        this.source = source;
        this.report = report;
        this.thread = new Thread(this::run, name);
        this.thread.setDaemon(true); // unshipped facts are safe on disk, so they need not hold up an exit
    }

    void start() {
        thread.start();
    }

    /** New facts arrived. This does not shorten the wait after a failure. */
    void notifyAppended() {
        wake(() -> !failing);
    }

    /** Somebody waits for the backlog (flush, shutdown): retry now, then quickly. */
    void hurry() {
        wake(() -> {
            delayMillis = IDLE_MILLIS;
            return true;
        });
    }

    /**
     * Another request got an answer, so the server may be back. Ingestion can still be what fails,
     * so this shortens the wait only to {@link #EARLY_RETRY_MILLIS}.
     */
    void serverAnswered() {
        wake(() -> failing && System.nanoTime() - triedNanos >= TimeUnit.MILLISECONDS.toNanos(EARLY_RETRY_MILLIS));
    }

    private void wake(BooleanSupplier condition) {
        lock.lock();
        try {
            if (condition.getAsBoolean()) {
                woken = true;
                changed.signalAll();
            }
        } finally {
            lock.unlock();
        }
    }

    /** Waits for the end of the next pass, or for the timeout. */
    void awaitPass(long nanos) throws InterruptedException {
        lock.lockInterruptibly();
        try {
            long before = passes;
            long left = nanos;
            while (passes == before && !stopping && left > 0) {
                left = changed.awaitNanos(left);
            }
        } finally {
            lock.unlock();
        }
    }

    /** Stops the thread, aborting a request in progress. */
    void stop() {
        lock.lock();
        try {
            stopping = true;
            changed.signalAll();
        } finally {
            lock.unlock();
        }
        thread.interrupt();
        boolean interrupted = false;
        while (thread.isAlive()) {
            try {
                thread.join();
            } catch (InterruptedException e) {
                interrupted = true; // finish: the files must not be closed under the thread
            }
        }
        if (interrupted) {
            Thread.currentThread().interrupt();
        }
    }

    private void run() {
        String lastFailure = null;
        while (true) {
            lock.lock();
            try {
                if (stopping) {
                    return;
                }
                woken = false;
                triedNanos = System.nanoTime();
            } finally {
                lock.unlock();
            }
            IOException failure;
            try {
                failure = pass();
            } catch (InterruptedException stopped) {
                return;
            }
            if (failure != null && !Objects.equals(failure.getMessage(), lastFailure)) {
                report.accept(new IOException(
                        "facts stay in the spool until the server accepts them: " + failure.getMessage(), failure));
            }
            lastFailure = failure == null ? null : failure.getMessage();
            if (!pause(failure)) {
                return;
            }
        }
    }

    private @Nullable IOException pass() throws InterruptedException {
        IOException failure = null;
        for (SpoolStore store : source.stores()) {
            try {
                ship(store);
                source.drained(store);
            } catch (IOException e) {
                failure = e; // the next store may still work: one bad file must not block the others
            }
        }
        return failure;
    }

    private void ship(SpoolStore store) throws IOException, InterruptedException {
        for (SpoolStore.Batch batch = store.batch(); batch != null; batch = store.batch()) {
            ByteArrayOutputStream compressed = new ByteArrayOutputStream();
            try (GZIPOutputStream gzip = new GZIPOutputStream(compressed)) {
                gzip.write(batch.body());
            }
            ServerConnection.Reply reply =
                    server.post("/v1/ingest", compressed.toByteArray(), true, REQUEST_TIMEOUT, MAX_REPLY);
            if (reply.status() != 200) {
                throw new RefusedException(reply.status(), reply.retryAfterSeconds());
            }
            if (!acknowledges(reply.body(), store.instance(), batch.end())) {
                throw new IOException("ingest sent an acknowledgement that does not match the batch");
            }
            store.acknowledge(batch.end());
        }
    }

    private static boolean acknowledges(byte[] body, String instance, long end) {
        try {
            Map<String, @Nullable Object> reply = Json.parseObject(body);
            return instance.equals(reply.get("instance_id"))
                    && reply.get("local_seq") instanceof JsonNumber number
                    && number.toLong().orElse(-1) == end;
        } catch (JsonException e) {
            return false;
        }
    }

    /** Waits before the next pass. Returns false if the shipper is stopping. */
    private boolean pause(@Nullable IOException failure) {
        lock.lock();
        try {
            passes++;
            failing = failure != null;
            changed.signalAll();
            if (failure == null) {
                delayMillis = IDLE_MILLIS;
                awaitWake(IDLE_MILLIS, true);
                return !stopping;
            }
            if (failure instanceof RefusedException refused && refused.retryAfterSeconds > 0) {
                // The server's own wish is not shortened.
                awaitWake(
                        TimeUnit.SECONDS.toMillis(Math.min(refused.retryAfterSeconds, MAX_RETRY_AFTER_SECONDS)), false);
            }
            long delay = delayMillis;
            delayMillis = Math.min(delay * 2, MAX_BACKOFF_MILLIS);
            // Jitter: processes that failed together must not all return together.
            awaitWake(ThreadLocalRandom.current().nextLong(delay / 2, delay + 1), true);
            return !stopping;
        } catch (InterruptedException stopped) {
            return false;
        } finally {
            lock.unlock();
        }
    }

    private void awaitWake(long millis, boolean wakeable) throws InterruptedException {
        long left = TimeUnit.MILLISECONDS.toNanos(millis);
        while (left > 0 && !stopping && !(wakeable && woken)) {
            left = changed.awaitNanos(left);
        }
    }
}
