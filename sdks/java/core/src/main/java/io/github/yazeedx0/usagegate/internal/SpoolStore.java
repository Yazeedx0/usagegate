package io.github.yazeedx0.usagegate.internal;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.channels.FileChannel;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import org.jspecify.annotations.Nullable;
import org.sqlite.SQLiteConfig;

/**
 * One spool file, locked by this process: an SQLite database with facts that the server has not
 * acknowledged.
 *
 * <p>Facts get gap-free sequence numbers inside the transaction that stores them. Reservations that
 * were requested but not yet dispatched are listed in {@code waiting}; a successor that adopts the
 * file of a dead process turns each of them into a release with evidence, because no intent for
 * them was ever committed.
 */
final class SpoolStore {
    static final String SUFFIX = ".javaspool.sqlite3";
    static final String LOCK_SUFFIX = ".lock";
    static final int MAX_BATCH_FACTS = 1000;
    static final int MAX_BATCH_BYTES = 1 << 20;

    // Every commit reaches stable storage (F_FULLFSYNC on macOS) before it returns.
    private static final List<String> PRAGMAS = List.of(
            "PRAGMA busy_timeout = 5000",
            "PRAGMA journal_mode = WAL",
            "PRAGMA synchronous = FULL",
            "PRAGMA fullfsync = 1",
            "PRAGMA checkpoint_fullfsync = 1");
    private static final Map<String, String> REQUIRED =
            Map.of("journal_mode", "wal", "synchronous", "2", "fullfsync", "1", "checkpoint_fullfsync", "1");
    private static final List<String> SCHEMA = List.of(
            "CREATE TABLE state (instance TEXT PRIMARY KEY, high INTEGER NOT NULL, ack INTEGER NOT NULL)",
            "CREATE TABLE queue (seq INTEGER PRIMARY KEY, body BLOB NOT NULL)",
            "CREATE TABLE waiting (rid TEXT PRIMARY KEY) WITHOUT ROWID",
            "CREATE TABLE dispatched (rid TEXT PRIMARY KEY) WITHOUT ROWID");

    @SuppressWarnings("ArrayRecordComponent") // batches are never compared
    record Batch(byte[] body, long end) {}

    record Counts(long queued, long waiting, long dispatched) {
        boolean isEmpty() {
            return queued == 0 && waiting == 0 && dispatched == 0;
        }
    }

    private interface Work {
        void run() throws SQLException, IOException;
    }

    private final Path path;
    private final long maxBytes;
    private final SpoolLock lock;
    private final Connection connection;
    private String instance = "";
    private boolean closed;

    private SpoolStore(Path path, long maxBytes, SpoolLock lock, Connection connection) {
        this.path = path;
        this.maxBytes = maxBytes;
        this.lock = lock;
        this.connection = connection;
    }

    /** Creates the file of a new instance. */
    static SpoolStore create(Path path, String instance, long maxBytes) throws IOException {
        SpoolStore store = open(path, instance, maxBytes);
        if (store == null) {
            throw new SpoolException(SpoolException.Kind.FAILED, "a new spool file is already locked: " + path);
        }
        return store;
    }

    /**
     * Takes over the file of a dead process. Returns null if its process is alive.
     *
     * @throws NoSuchFileException if the file was retired in the meantime
     */
    static @Nullable SpoolStore adopt(Path path, long maxBytes) throws IOException {
        return open(path, null, maxBytes);
    }

    private static @Nullable SpoolStore open(Path path, @Nullable String newInstance, long maxBytes)
            throws IOException {
        SpoolLock lock = SpoolLock.tryAcquire(lockPath(path));
        if (lock == null) {
            return null;
        }
        Connection connection = null;
        try {
            if (newInstance == null) {
                if (!Files.exists(path)) {
                    throw new NoSuchFileException(path.toString());
                }
            } else {
                Files.createFile(path, Spool.OWNER_FILE);
            }
            connection = new SQLiteConfig().createConnection("jdbc:sqlite:" + path);
            SpoolStore store = new SpoolStore(path, maxBytes, lock, connection);
            store.configure();
            if (newInstance == null) {
                store.check();
            } else {
                store.initialize(newInstance);
                syncDirectory(path.toAbsolutePath().getParent());
            }
            lock = null;
            connection = null;
            return store;
        } catch (SQLException e) {
            throw new SpoolException(
                    newInstance == null ? SpoolException.Kind.DAMAGED : SpoolException.Kind.FAILED,
                    "SQLite cannot open the spool: " + e.getMessage(),
                    e);
        } finally {
            if (connection != null) {
                closeQuietly(connection);
            }
            if (lock != null) {
                lock.close();
            }
        }
    }

    private static void closeQuietly(Connection connection) {
        try {
            connection.close();
        } catch (SQLException alreadyFailing) {
            // The caller reports the first failure.
        }
    }

    private static Path lockPath(Path path) {
        return path.resolveSibling(path.getFileName() + LOCK_SUFFIX);
    }

    /** Makes a new directory entry durable. */
    static void syncDirectory(@Nullable Path directory) throws IOException {
        if (directory != null) {
            try (FileChannel channel = FileChannel.open(directory, StandardOpenOption.READ)) {
                channel.force(true);
            }
        }
    }

    Path path() {
        return path;
    }

    String instance() {
        return instance;
    }

    private void execute(String sql) throws SQLException {
        try (Statement statement = connection.createStatement()) {
            statement.execute(sql);
        }
    }

    private void update(String sql, Object... arguments) throws SQLException {
        try (PreparedStatement statement = connection.prepareStatement(sql)) {
            for (int i = 0; i < arguments.length; i++) {
                statement.setObject(i + 1, arguments[i]);
            }
            statement.executeUpdate();
        }
    }

    private long number(String sql) throws SQLException {
        try (Statement statement = connection.createStatement();
                ResultSet row = statement.executeQuery(sql)) {
            if (!row.next()) {
                throw new SQLException("no result for " + sql);
            }
            return row.getLong(1);
        }
    }

    String pragma(String name) throws SQLException {
        try (Statement statement = connection.createStatement();
                ResultSet row = statement.executeQuery("PRAGMA " + name)) {
            return row.next() ? String.valueOf(row.getString(1)) : "";
        }
    }

    private void configure() throws SQLException, SpoolException {
        for (String pragma : PRAGMAS) {
            execute(pragma);
        }
        for (Map.Entry<String, String> wanted : REQUIRED.entrySet()) {
            String actual = pragma(wanted.getKey());
            if (!actual.equals(wanted.getValue())) {
                throw new SpoolException(
                        SpoolException.Kind.FAILED,
                        "the file system does not support a durable spool: " + wanted.getKey() + " is " + actual);
            }
        }
    }

    private void initialize(String newInstance) throws IOException {
        instance = newInstance;
        transact(() -> {
            for (String table : SCHEMA) {
                execute(table);
            }
            update("INSERT INTO state VALUES (?, 0, 0)", newInstance);
        });
    }

    /** Verifies the file and that no fact is missing between acknowledged and stored ones. */
    private void check() throws SQLException, SpoolException {
        String integrity = pragma("integrity_check(1)");
        if (!integrity.equals("ok")) {
            throw new SpoolException(SpoolException.Kind.DAMAGED, "the spool is damaged: " + integrity);
        }
        if (number("SELECT count(*) FROM sqlite_master WHERE name = 'state'") == 0) {
            throw new SpoolException(SpoolException.Kind.UNINITIALIZED, "the spool was never initialized");
        }
        try (Statement statement = connection.createStatement();
                ResultSet row = statement.executeQuery("SELECT instance, high, ack, (SELECT count(*) FROM queue),"
                        + " (SELECT coalesce(min(seq), ack + 1) FROM queue),"
                        + " (SELECT coalesce(max(seq), high) FROM queue) FROM state")) {
            if (!row.next()) {
                throw new SpoolException(SpoolException.Kind.DAMAGED, "the spool is damaged: it has no state");
            }
            instance = String.valueOf(row.getString(1));
            long high = row.getLong(2);
            long acknowledged = row.getLong(3);
            if (acknowledged < 0
                    || row.getLong(4) != high - acknowledged
                    || row.getLong(5) != acknowledged + 1
                    || row.getLong(6) != high) {
                throw new SpoolException(
                        SpoolException.Kind.DAMAGED,
                        "the spool is damaged: facts between " + (acknowledged + 1) + " and " + high + " are missing");
            }
        }
    }

    private void requireOpen() throws SpoolException {
        if (closed) {
            throw new SpoolException(SpoolException.Kind.CLOSED, "the spool is closed");
        }
    }

    private static SpoolException failed(SQLException e) {
        return new SpoolException(SpoolException.Kind.FAILED, "SQLite: " + e.getMessage(), e);
    }

    /** Runs one durable transaction: a fact either commits or fails, it is never left undecided. */
    private synchronized void transact(Work work) throws IOException {
        requireOpen();
        try {
            execute("BEGIN IMMEDIATE");
            boolean committed = false;
            try {
                work.run();
                execute("COMMIT");
                committed = true;
            } finally {
                if (!committed) {
                    rollback();
                }
            }
        } catch (SQLException e) {
            throw failed(e);
        }
    }

    private void rollback() {
        try {
            execute("ROLLBACK");
        } catch (SQLException alreadyRolledBack) {
            // SQLite ends the transaction itself after some errors, such as a full disk.
        }
    }

    private void requireCapacity() throws SQLException, SpoolException {
        long used = number("SELECT (page_count - freelist_count) * page_size"
                + " FROM pragma_page_count, pragma_freelist_count, pragma_page_size");
        if (used >= maxBytes) {
            throw new SpoolException(
                    SpoolException.Kind.FULL, "the spool is full (" + used + " of " + maxBytes + " bytes)");
        }
    }

    /** Records, before admission, that a reservation may exist on the server. */
    void track(String reservationId) throws IOException {
        transact(() -> {
            requireCapacity();
            update("INSERT INTO waiting VALUES (?)", reservationId);
        });
    }

    /**
     * Stores facts in one transaction. A full spool refuses only new dispatches: the outcome of
     * money that was already spent is always recorded.
     */
    void append(Fact... facts) throws IOException {
        transact(() -> insert(List.of(facts)));
    }

    private void insert(List<Fact> facts) throws SQLException, SpoolException {
        long high = number("SELECT high FROM state");
        for (Fact fact : facts) {
            if (fact.kind() == Fact.Kind.ATTEMPT_INTENT) {
                requireCapacity();
            }
            byte[] body = fact.encode(instance, ++high);
            if (body.length > MAX_BATCH_BYTES - 2) {
                throw new SpoolException(
                        SpoolException.Kind.FAILED, "a fact of " + body.length + " bytes cannot be shipped");
            }
            String reservationId = fact.reservationId();
            update("INSERT INTO queue VALUES (?, ?)", high, body);
            switch (fact.kind()) {
                case ATTEMPT_INTENT, ATTEMPT_FINISHED ->
                    update("INSERT OR IGNORE INTO dispatched VALUES (?)", reservationId);
                case RESERVATION_SETTLED -> update("DELETE FROM dispatched WHERE rid = ?", reservationId);
                case RESERVATION_ABANDONED, RESERVATION_RELEASED -> {}
            }
            update("DELETE FROM waiting WHERE rid = ?", reservationId);
        }
        update("UPDATE state SET high = ?", high);
    }

    /**
     * Turns every tracked but undispatched reservation into a release with evidence. Only for an
     * adopted file, whose process is known to be dead.
     */
    void releaseWaiting(Instant at) throws IOException {
        transact(() -> {
            List<String> waiting = new ArrayList<>();
            try (Statement statement = connection.createStatement();
                    ResultSet rows = statement.executeQuery("SELECT rid FROM waiting ORDER BY rid")) {
                while (rows.next()) {
                    waiting.add(String.valueOf(rows.getString(1)));
                }
            }
            if (waiting.isEmpty()) {
                return;
            }
            long highest = number("SELECT high FROM state") + waiting.size();
            insert(waiting.stream()
                    .map(id -> Fact.released(id, at, instance, highest))
                    .toList());
        });
    }

    /** Returns the oldest unacknowledged facts as a JSON array, or null if there are none. */
    synchronized @Nullable Batch batch() throws SpoolException {
        requireOpen();
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        long end = 0;
        try (Statement statement = connection.createStatement();
                ResultSet rows =
                        statement.executeQuery("SELECT seq, body FROM queue ORDER BY seq LIMIT " + MAX_BATCH_FACTS)) {
            while (rows.next()) {
                byte[] fact = rows.getBytes(2);
                if (end > 0 && body.size() + fact.length + 2 > MAX_BATCH_BYTES) {
                    break;
                }
                body.write(end == 0 ? '[' : ',');
                body.writeBytes(fact);
                end = rows.getLong(1);
            }
        } catch (SQLException e) {
            throw failed(e);
        }
        if (end == 0) {
            return null;
        }
        body.write(']');
        return new Batch(body.toByteArray(), end);
    }

    void acknowledge(long end) throws IOException {
        transact(() -> {
            update("DELETE FROM queue WHERE seq <= ?", end);
            update("UPDATE state SET ack = max(ack, ?)", end);
        });
    }

    /** Returns the sequence number of the last stored fact. */
    synchronized long highest() throws SpoolException {
        requireOpen();
        try {
            return number("SELECT high FROM state");
        } catch (SQLException e) {
            throw failed(e);
        }
    }

    /** Returns the sequence number of the last fact that the server acknowledged. */
    synchronized long acknowledged() throws SpoolException {
        requireOpen();
        try {
            return number("SELECT ack FROM state");
        } catch (SQLException e) {
            throw failed(e);
        }
    }

    synchronized Counts counts() throws SpoolException {
        requireOpen();
        try {
            return new Counts(
                    number("SELECT count(*) FROM queue"),
                    number("SELECT count(*) FROM waiting"),
                    number("SELECT count(*) FROM dispatched"));
        } catch (SQLException e) {
            throw failed(e);
        }
    }

    /** Releases the file. To retire it means to delete it first, under its lock. */
    synchronized void close(boolean retire) throws IOException {
        if (closed) {
            return;
        }
        closed = true;
        try {
            connection.close();
            if (retire) {
                delete(path);
            }
        } catch (SQLException e) {
            throw failed(e);
        } finally {
            lock.close();
        }
    }

    static void delete(Path path) throws IOException {
        for (String suffix : List.of("", "-wal", "-shm", LOCK_SUFFIX)) {
            Files.deleteIfExists(path.resolveSibling(path.getFileName() + suffix));
        }
    }
}
