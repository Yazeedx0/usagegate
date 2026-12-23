package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.RequestReader;
import io.github.yazeedx0.usagegate.internal.ServerConnection;
import io.github.yazeedx0.usagegate.internal.Spool;
import io.github.yazeedx0.usagegate.pricing.BoundQuality;
import io.github.yazeedx0.usagegate.pricing.Quote;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import java.io.IOException;
import java.net.http.HttpClient;
import java.time.Clock;
import java.time.Duration;
import java.util.List;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Enforces budgets for the provider calls of one process. Create one and share it; it is safe for
 * concurrent use.
 *
 * <p>Provider requests travel directly from the application to the provider. Before each request,
 * UsageGate reserves its worst-case cost on a server and records the dispatch in a durable local
 * spool; afterwards it reports the usage counters of the provider. The server knows the prices: it
 * computes the bound from the measured size of the request, and the cost from the counters. Prompts
 * and completions never leave the application.
 *
 * <p>The SDK fails closed. If the server cannot decide, the spool cannot be written or the cost has
 * no bound, then the provider is not called and an exception says why. Client leases and {@code
 * fail_open} are not supported: budgets that allow them are enforced by direct admission here.
 *
 * <p>A dispatched attempt whose cost is unknown is reported as uncertain, never as free. That holds
 * for timeouts, cancelled calls, interrupted streams and crashed processes.
 */
public final class UsageGate implements AutoCloseable {
    private static final Duration CLOSE_TIMEOUT = Duration.ofSeconds(10);
    private static final int ASYNC_THREADS = 256;
    private static final int ASYNC_QUEUE = 4096;

    private final UsageGateConfig config;
    private final Spool spool;
    private final Reservation.Services services;
    private final ExecutorService asyncExecutor;
    private final boolean ownsExecutor;
    private final AtomicBoolean closed = new AtomicBoolean();

    private UsageGate(UsageGateConfig config, Clock clock, List<NonBillable> nonBillable) {
        this.config = config;
        HttpClient http = config.httpClient != null
                ? config.httpClient
                : HttpClient.newBuilder()
                        .version(HttpClient.Version.HTTP_1_1)
                        .followRedirects(HttpClient.Redirect.NEVER)
                        .connectTimeout(Duration.ofSeconds(5))
                        .build();
        ServerConnection server = new ServerConnection(http, config.serverUrl, config.apiKey);
        try {
            spool = Spool.open(config.spoolDirectory, config.spoolMaxBytes, server, clock, this::report);
        } catch (IOException e) {
            throw new SpoolUnavailableException(e);
        }
        AdmissionClient admission = new AdmissionClient(server, config.admissionTimeout, spool::serverAnswered);
        services = new Reservation.Services(admission, spool, nonBillable, config.lease, clock);
        ownsExecutor = config.asyncExecutor == null;
        asyncExecutor = config.asyncExecutor == null ? daemonThreads() : config.asyncExecutor;
    }

    private static ExecutorService daemonThreads() {
        AtomicInteger count = new AtomicInteger();
        ThreadPoolExecutor threads = new ThreadPoolExecutor(
                ASYNC_THREADS, ASYNC_THREADS, 30, TimeUnit.SECONDS, new ArrayBlockingQueue<>(ASYNC_QUEUE), task -> {
                    Thread thread = new Thread(task, "usagegate-async-" + count.incrementAndGet());
                    thread.setDaemon(true);
                    return thread;
                });
        threads.allowCoreThreadTimeOut(true);
        return threads;
    }

    /**
     * Opens the spool and starts shipping facts in the background, including those that crashed
     * processes left behind. It does not contact the server itself.
     *
     * @param config the settings
     * @return a client; close it at the end of the process
     * @throws SpoolUnavailableException if the spool cannot be created
     */
    public static UsageGate open(UsageGateConfig config) {
        return new UsageGate(config, Clock.systemUTC(), NonBillable.builtin());
    }

    static UsageGate open(UsageGateConfig config, Clock clock, List<NonBillable> nonBillable) {
        return new UsageGate(config, clock, nonBillable);
    }

    /**
     * Returns the guard for provider requests, which admits, retries and settles them by itself.
     *
     * @return a guard with default settings
     */
    public Guard guard() {
        return new Guard(this);
    }

    /**
     * Asks the server for the bound that it would reserve now for one attempt of a request. This is
     * one round trip that reserves nothing; no guarded call and no reservation needs it. {@link
     * Bound#measured} prepares a reservation without it.
     *
     * @param provider the provider name, such as {@code openai}
     * @param api the API name, such as {@code chat.completions}
     * @param body the JSON body of the request
     * @return the quote
     * @throws UnboundedRequestException if the cost has no bound
     * @throws AdmissionRejectedException if the server refuses the request itself
     * @throws EnforcementUnavailableException if the server does not answer in time
     * @throws IncompatibleServerException if the server is older than this SDK needs
     */
    public Quote quote(String provider, String api, byte[] body) {
        return services.admission().quote(RequestReader.measure(provider, api, body));
    }

    /**
     * Admits one call.
     *
     * @param bound the worst-case cost of one attempt
     * @return the reservation; close it
     * @see #reserve(Bound, ReserveOptions)
     */
    public Reservation reserve(Bound bound) {
        return reserve(bound, ReserveOptions.NONE);
    }

    /**
     * Admits one call: it holds the bound on every budget that matches the tags.
     *
     * @param bound the worst-case cost of one attempt
     * @param options tags and customer of the call
     * @return the reservation; close it
     * @throws BudgetExceededException if a budget denies the call
     * @throws UnboundedRequestException if the cost has no bound, or none that strict enforcement
     *     accepts
     * @throws EnforcementUnavailableException if the server does not decide in time
     * @throws AdmissionRejectedException if the server refuses the request itself
     * @throws IncompatibleServerException if the server is older than this SDK needs
     * @throws SpoolUnavailableException if the reservation cannot be recorded
     */
    public Reservation reserve(Bound bound, ReserveOptions options) {
        return reserve(bound, options, false);
    }

    /**
     * @param strictCall enforces strictly even if the client does not
     */
    Reservation reserve(Bound bound, ReserveOptions options, boolean strictCall) {
        boolean strict = strictCall || config.strict;
        if (strict && bound.measurement() == null && bound.quality() != BoundQuality.VERIFIED) {
            throw new UnboundedRequestException(List.of("strict enforcement needs a verified bound"));
        }
        return Reservation.admit(services, bound, strict, options.effectiveTags(config.tags), options);
    }

    ExecutorService asyncExecutor() {
        return asyncExecutor;
    }

    /** Reports a problem that must not end the current call. */
    void report(Throwable error) {
        try {
            config.onError.accept(error);
        } catch (RuntimeException broken) {
            System.getLogger("io.github.yazeedx0.usagegate")
                    .log(System.Logger.Level.ERROR, "the onError listener failed", broken);
        }
    }

    /**
     * Waits until the server has acknowledged every fact recorded so far.
     *
     * @param timeout how long to wait
     * @return false if the time ran out first
     */
    public boolean flush(Duration timeout) {
        try {
            return spool.flush(timeout);
        } catch (IOException e) {
            throw new SpoolUnavailableException(e);
        } catch (InterruptedException e) {
            throw CallInterruptedException.restoring(e);
        }
    }

    /**
     * Ships the remaining facts for up to 10 seconds and releases the spool. Facts that remain are
     * reported to {@link UsageGateConfig.Builder#onError}. They are not lost: the next process that
     * uses the spool directory ships them. Finish all calls and close all streams first.
     */
    @Override
    public void close() {
        close(CLOSE_TIMEOUT);
    }

    /**
     * Like {@link #close()}, with another time limit.
     *
     * @param timeout how long to ship remaining facts
     * @return whether the server has acknowledged every fact; true if the client was already closed
     */
    public boolean close(Duration timeout) {
        if (closed.getAndSet(true)) {
            return true;
        }
        if (ownsExecutor) {
            asyncExecutor.shutdown();
        }
        try {
            boolean interrupted = false;
            try {
                spool.flush(timeout);
            } catch (InterruptedException e) {
                interrupted = true;
            }
            long unshipped = spool.close();
            if (interrupted) {
                Thread.currentThread().interrupt();
            }
            if (unshipped > 0) {
                report(new UsageGateException(
                        unshipped + " facts stay in the spool; the next process that uses its directory ships them"));
            }
            return unshipped == 0;
        } catch (IOException e) {
            report(new SpoolUnavailableException(e));
            return false;
        }
    }
}
