package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Spool;
import java.net.URI;
import java.net.http.HttpClient;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.function.Consumer;
import org.jspecify.annotations.Nullable;

/** The settings of a {@link UsageGate} client. */
public final class UsageGateConfig {
    private static final Duration MAX_LEASE = Duration.ofHours(1);

    final String serverUrl;
    final String apiKey;
    final Path spoolDirectory;
    final long spoolMaxBytes;
    final Map<String, String> tags;
    final boolean strict;
    final Duration admissionTimeout;
    final Duration lease;
    final @Nullable HttpClient httpClient;
    final @Nullable ExecutorService asyncExecutor;
    final Consumer<Throwable> onError;

    private UsageGateConfig(Builder builder) {
        serverUrl = builder.serverUrl;
        apiKey = builder.apiKey;
        spoolDirectory = builder.spoolDirectory;
        spoolMaxBytes = builder.spoolMaxBytes;
        tags = builder.tags;
        strict = builder.strict;
        admissionTimeout = builder.admissionTimeout;
        lease = builder.lease;
        httpClient = builder.httpClient;
        asyncExecutor = builder.asyncExecutor;
        onError = builder.onError;
    }

    /**
     * Starts a configuration.
     *
     * @param serverUrl the base URL of the UsageGate server, http or https
     * @param apiKey the UsageGate API key
     * @param spoolDirectory a directory on a local disk that survives restarts. Processes may share
     *     it. A restarted process ships what its predecessor left there, so do not put it on tmpfs.
     * @return a builder
     */
    public static Builder builder(String serverUrl, String apiKey, Path spoolDirectory) {
        return new Builder(serverUrl, apiKey, spoolDirectory);
    }

    static void requireLease(Duration lease) {
        if (lease.compareTo(Duration.ofSeconds(1)) < 0
                || lease.compareTo(MAX_LEASE) > 0
                || !lease.equals(Duration.ofSeconds(lease.toSeconds()))) {
            throw new IllegalArgumentException("a lease must be whole seconds between 1 second and 1 hour");
        }
    }

    /** Returns the server and the spool directory; never the API key. */
    @Override
    public String toString() {
        return "UsageGateConfig[" + serverUrl + ", " + spoolDirectory + "]";
    }

    /** Collects settings. */
    public static final class Builder {
        private final String serverUrl;
        private final String apiKey;
        private final Path spoolDirectory;
        private long spoolMaxBytes = Spool.DEFAULT_BYTES;
        private Map<String, String> tags = Map.of();
        private boolean strict;
        private Duration admissionTimeout = Duration.ofSeconds(10);
        private Duration lease = Duration.ofMinutes(10);
        private @Nullable HttpClient httpClient;
        private @Nullable ExecutorService asyncExecutor;
        private Consumer<Throwable> onError = Log::warn;

        private Builder(String serverUrl, String apiKey, Path spoolDirectory) {
            URI uri = URI.create(serverUrl);
            if (uri.getHost() == null || !("http".equals(uri.getScheme()) || "https".equals(uri.getScheme()))) {
                throw new IllegalArgumentException("the server URL must be an http or https URL");
            }
            if (apiKey.isEmpty() || apiKey.chars().anyMatch(c -> c <= ' ' || c > '~')) {
                throw new IllegalArgumentException("the API key needs printable ASCII characters without spaces");
            }
            String base = serverUrl;
            while (base.endsWith("/")) {
                base = base.substring(0, base.length() - 1);
            }
            this.serverUrl = base;
            this.apiKey = apiKey;
            this.spoolDirectory = spoolDirectory;
        }

        /**
         * Limits the spool file of this process (default 1 GiB). When it is reached, new calls are
         * refused until the server has accepted older facts.
         *
         * @param bytes at least 65536
         * @return this builder
         */
        public Builder spoolMaxBytes(long bytes) {
            if (bytes < Spool.MIN_BYTES) {
                throw new IllegalArgumentException("spoolMaxBytes must be at least " + Spool.MIN_BYTES);
            }
            spoolMaxBytes = bytes;
            return this;
        }

        /**
         * Sets tags that apply to every call of the client.
         *
         * @param defaults names and values, each 1 to 128 characters
         * @return this builder
         */
        public Builder tags(Map<String, String> defaults) {
            ReserveOptions.requireTags(defaults);
            tags = Map.copyOf(defaults);
            return this;
        }

        /**
         * Refuses every request whose bound the server cannot verify, and every bound that the caller
         * states. The prices and token rules that a server ships are not verified, so a strict client
         * refuses every call until the organization has verified prices.
         *
         * @param refuse whether to refuse them
         * @return this builder
         */
        public Builder strict(boolean refuse) {
            strict = refuse;
            return this;
        }

        /**
         * Limits how long one admission or quote is retried (default 10 seconds).
         *
         * @param timeout a positive duration
         * @return this builder
         */
        public Builder admissionTimeout(Duration timeout) {
            if (timeout.isNegative() || timeout.isZero()) {
                throw new IllegalArgumentException("the admission timeout must be positive");
            }
            admissionTimeout = timeout;
            return this;
        }

        /**
         * Sets how long a reservation lives without extension (default 10 minutes). It should exceed
         * the longest expected provider call.
         *
         * @param duration whole seconds, from 1 second to 1 hour
         * @return this builder
         */
        public Builder lease(Duration duration) {
            requireLease(duration);
            lease = duration;
            return this;
        }

        /**
         * Sets the HTTP client for the UsageGate server, for example to configure a proxy or TLS. It
         * must not follow redirects with the API key to hosts you do not trust. UsageGate does not
         * close it.
         *
         * @param client the client
         * @return this builder
         */
        public Builder httpClient(HttpClient client) {
            httpClient = client;
            return this;
        }

        /**
         * Sets the executor of asynchronous guarded calls. Each call occupies one of its threads
         * until the provider answers. The default has up to 256 daemon threads; on Java 21 and later,
         * {@code Executors.newVirtualThreadPerTaskExecutor()} is a good choice. UsageGate does not
         * close it.
         *
         * @param executor the executor
         * @return this builder
         */
        public Builder asyncExecutor(ExecutorService executor) {
            asyncExecutor = executor;
            return this;
        }

        /**
         * Receives problems that no call reports: facts that could not be shipped yet, usage that
         * could not be read, damaged spool files. The default logs them with {@link System.Logger}.
         * The exceptions contain no prompts, completions or credentials.
         *
         * @param listener must not block; it can be called from several threads
         * @return this builder
         */
        public Builder onError(Consumer<Throwable> listener) {
            onError = listener;
            return this;
        }

        /**
         * Finishes the configuration.
         *
         * @return the configuration
         */
        public UsageGateConfig build() {
            return new UsageGateConfig(this);
        }
    }

    private static final class Log {
        private static final System.Logger LOGGER = System.getLogger("io.github.yazeedx0.usagegate");

        static void warn(Throwable error) {
            LOGGER.log(System.Logger.Level.WARNING, String.valueOf(error.getMessage()));
        }
    }
}
