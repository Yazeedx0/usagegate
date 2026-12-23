package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Fact;
import io.github.yazeedx0.usagegate.internal.Spool;
import io.github.yazeedx0.usagegate.internal.Uuid7;
import io.github.yazeedx0.usagegate.usage.UsageEvidence;
import java.io.IOException;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.locks.ReentrantLock;
import org.jspecify.annotations.Nullable;

/**
 * An admitted hold for one logical call. Always close it, usually with try-with-resources; that
 * does nothing after {@link #settle}. Methods are safe for concurrent use.
 */
public final class Reservation implements AutoCloseable {
    static final int MAX_ATTEMPTS = 1000;
    /** How close to its deadline a reservation is extended before the next attempt. */
    private static final Duration EXTEND_BEFORE = Duration.ofSeconds(30);

    /** The parts of the client that a reservation uses. */
    record Services(
            AdmissionClient admission, Spool spool, List<NonBillable> nonBillable, Duration lease, Clock clock) {}

    private final Services services;
    private final String id;
    private final String logicalCallId;
    private final Map<String, String> tags;
    private final Bound bound;

    private final ReentrantLock lock = new ReentrantLock();
    private boolean closed;
    private long attemptBound; // the most that one attempt can cost
    private long hold;
    private long committed; // the bounds of the attempts that may have been billed
    private @Nullable Instant deadline;
    private int attempts;
    private @Nullable Attempt last;
    private long sequence;

    private Reservation(Services services, String id, String logicalCallId, Map<String, String> tags, Bound bound) {
        this.services = services;
        this.id = id;
        this.logicalCallId = logicalCallId;
        this.tags = tags;
        this.bound = bound;
    }

    static Reservation admit(
            Services services, Bound bound, boolean strict, Map<String, String> tags, ReserveOptions options) {
        CallInterruptedException.check();
        String logicalCallId = options.logicalCallId();
        Reservation reservation = new Reservation(
                services, Uuid7.next(), logicalCallId == null ? Uuid7.next() : logicalCallId, tags, bound);
        // From here on the server may hold budget for this id. If the process dies, its successor
        // finds the id in the spool and proves that nothing was dispatched.
        try {
            services.spool().track(reservation.id);
        } catch (IOException e) {
            throw new SpoolUnavailableException(e);
        }
        try {
            AdmissionClient.Admitted result = services.admission()
                    .admit(new AdmissionClient.Request(
                            reservation.id,
                            reservation.logicalCallId,
                            tags,
                            bound,
                            strict,
                            services.lease(),
                            options.customer()));
            reservation.attemptBound = result.boundNano();
            reservation.hold = result.holdNano();
            reservation.deadline = result.deadline();
            return reservation;
        } catch (RuntimeException refused) {
            try {
                reservation.close();
            } catch (SpoolUnavailableException e) {
                refused.addSuppressed(e);
            }
            throw refused;
        }
    }

    /**
     * Returns the reservation id.
     *
     * @return a UUIDv7
     */
    public String id() {
        return id;
    }

    /**
     * Returns the id that all reservations of one logical call share.
     *
     * @return a UUIDv7
     */
    public String logicalCallId() {
        return logicalCallId;
    }

    /**
     * Returns the amount that is currently held.
     *
     * @return nano-USD
     */
    public long holdNano() {
        lock.lock();
        try {
            return hold;
        } finally {
            lock.unlock();
        }
    }

    private void requireOpen() {
        if (closed) {
            throw new IllegalStateException("reservation " + id + " is closed");
        }
    }

    private void append(Fact... facts) {
        try {
            services.spool().append(facts);
        } catch (IOException e) {
            throw new SpoolUnavailableException(e);
        }
    }

    private Instant now() {
        return services.clock().instant();
    }

    /**
     * Starts an attempt. It extends the reservation if it is about to expire, tops it up if earlier
     * attempts may already have used the hold, and makes the dispatch intent durable. Send the
     * request only if this returns, and then report the result with {@link Attempt#succeed} or
     * {@link Attempt#fail}.
     *
     * @return the attempt
     * @throws BudgetExceededException if a budget refuses the top-up
     * @throws EnforcementUnavailableException if the server does not decide in time
     * @throws SpoolUnavailableException if the intent cannot be stored
     * @throws IllegalStateException if the previous attempt is not finished or was successful
     */
    public Attempt begin() {
        lock.lock();
        try {
            requireOpen();
            if (last != null && last.succeeded) {
                throw new IllegalStateException("an attempt already succeeded; settle the reservation");
            }
            if (last != null && last.outcome == null) {
                throw new IllegalStateException("the previous attempt is not finished");
            }
            if (attempts >= MAX_ATTEMPTS) {
                throw new IllegalStateException("a reservation has at most " + MAX_ATTEMPTS + " attempts");
            }
            CallInterruptedException.check();
            if (deadline != null && Duration.between(now(), deadline).compareTo(EXTEND_BEFORE) < 0) {
                extendLocked(services.lease());
            }
            long missing = attemptBound - (hold - committed);
            if (missing > 0) {
                topUpLocked(missing);
            }
            Attempt attempt = new Attempt(this, attempts + 1, Uuid7.next());
            append(Fact.intent(id, ++sequence, now(), attempt.number(), attempt.intentId));
            attempts++;
            last = attempt;
            committed += attemptBound;
            return attempt;
        } finally {
            lock.unlock();
        }
    }

    /**
     * Keeps the reservation alive, for calls longer than the lease of the client.
     *
     * @param lease how long from now, in whole seconds, from 1 second to 1 hour
     */
    public void extend(Duration lease) {
        UsageGateConfig.requireLease(lease);
        lock.lock();
        try {
            requireOpen();
            extendLocked(lease);
        } finally {
            lock.unlock();
        }
    }

    private void extendLocked(Duration lease) {
        AdmissionClient.Admitted result = services.admission().extend(id, lease);
        if (result.deadline() != null) {
            deadline = result.deadline();
        }
    }

    /**
     * Adds to the hold. {@link #begin} does this by itself when an attempt needs it.
     *
     * @param nano nano-USD, at least 1
     */
    public void topUp(long nano) {
        if (nano < 1) {
            throw new IllegalArgumentException("a top-up needs a positive amount");
        }
        lock.lock();
        try {
            requireOpen();
            topUpLocked(nano);
        } finally {
            lock.unlock();
        }
    }

    private void topUpLocked(long nano) {
        AdmissionClient.Admitted result = services.admission().topUp(id, Uuid7.next(), nano);
        hold = result.holdNano();
        if (result.deadline() != null) {
            deadline = result.deadline();
        }
    }

    private void requireUnfinished(Attempt attempt) {
        requireOpen();
        if (attempt.outcome != null) {
            throw new IllegalStateException("the attempt is already finished");
        }
    }

    void succeed(Attempt attempt) {
        lock.lock();
        try {
            requireUnfinished(attempt);
            attempt.succeeded = true;
            attempt.outcome = Outcome.UNCERTAIN;
        } finally {
            lock.unlock();
        }
    }

    Outcome fail(Attempt attempt, Failure failure) {
        lock.lock();
        try {
            requireUnfinished(attempt);
            Outcome outcome =
                    NonBillable.classify(failure, bound.provider(), bound.api(), services.nonBillable(), now());
            attempt.outcome = outcome;
            if (outcome.isFree()) {
                committed -= attemptBound;
            }
            append(finished(attempt, outcome, failure.status(), failure.requestId(), failure.type(), null));
            return outcome;
        } finally {
            lock.unlock();
        }
    }

    private Fact finished(
            Attempt attempt,
            Outcome outcome,
            int httpStatus,
            @Nullable String requestId,
            @Nullable String errorClass,
            Fact.@Nullable PricedUsage usage) {
        return Fact.finished(
                id,
                ++sequence,
                now(),
                new Fact.Finish(
                        attempt.number(), attempt.intentId, outcome.wire(), httpStatus, requestId, errorClass, usage));
    }

    /**
     * Durably records the usage of the successful attempt and closes the reservation. It works
     * without the server: the spool ships the facts.
     *
     * @param settlement the evidence; usage of another provider or API is ignored
     * @return what is known about the cost
     * @throws SpoolUnavailableException if the facts cannot be stored. The reservation is closed
     *     all the same: its intent is durable, so the server ends up with an uncertain charge and
     *     never with a free one.
     */
    public Outcome settle(Settlement settlement) {
        lock.lock();
        try {
            requireOpen();
            if (last == null || !last.succeeded) {
                throw new IllegalStateException("settling needs a successful attempt");
            }
            UsageEvidence usage = settlement.usage();
            if (usage != null
                    && !(usage.provider().equals(bound.provider())
                            && usage.api().equals(bound.api()))) {
                usage = null; // evidence about another call proves nothing about this one
            }
            Map<String, String> requested = bound.requested();
            Outcome outcome = Outcome.of(usage);
            finish(finished(
                    last,
                    outcome,
                    settlement.httpStatus(),
                    settlement.requestId(),
                    null,
                    usage == null
                            ? null
                            : new Fact.PricedUsage(usage, bound.model(), requested == null ? Map.of() : requested)));
            return outcome;
        } finally {
            lock.unlock();
        }
    }

    private void finish(@Nullable Fact lastAttempt) {
        closed = true;
        Fact settled = Fact.settled(id, ++sequence, now(), attempts, tags);
        if (lastAttempt == null) {
            append(settled);
        } else {
            append(lastAttempt, settled);
        }
    }

    /**
     * Ends the reservation. Without attempts, the hold is released with proof that nothing was
     * dispatched. Otherwise the attempts are settled as reported, and an unreported one as uncertain.
     */
    @Override
    public void close() {
        lock.lock();
        try {
            if (closed) {
                return;
            }
            if (last == null) {
                closed = true;
                append(Fact.abandoned(id, ++sequence, now()));
            } else if (last.succeeded || last.outcome == null) {
                finish(finished(last, Outcome.UNCERTAIN, 0, null, null, null));
            } else {
                finish(null);
            }
        } finally {
            lock.unlock();
        }
    }

    /**
     * Sends one attempt.
     *
     * @param <T> the type of the result
     */
    @FunctionalInterface
    public interface Sender<T> {
        /**
         * Dispatches at most one provider request, without retries of its own.
         *
         * @param attempt the attempt
         * @return the result
         * @throws IOException if the connection fails
         * @throws InterruptedException if the thread is interrupted
         */
        T send(Attempt attempt) throws IOException, InterruptedException;
    }

    /**
     * Calls the sender until it succeeds or its error is not retryable. Each call is a new attempt
     * with its own durable intent. Afterwards, record the usage with {@link #settle}.
     *
     * @param <T> the type of the result
     * @param profile decides which errors are retried
     * @param maxRetries the retries after the first attempt, from 0 to 999
     * @param sender sends one attempt
     * @return the result of the successful attempt
     * @throws IOException the last failure
     * @throws InterruptedException if the sender was interrupted
     */
    public <T> T run(RetryProfile profile, int maxRetries, Sender<T> sender) throws IOException, InterruptedException {
        if (maxRetries < 0 || maxRetries >= MAX_ATTEMPTS) {
            throw new IllegalArgumentException("maxRetries must be between 0 and " + (MAX_ATTEMPTS - 1));
        }
        for (int retries = 0; ; retries++) {
            Attempt attempt = begin();
            Failure failure;
            try {
                T result = sender.send(attempt);
                attempt.succeed();
                return result;
            } catch (IOException | InterruptedException | RuntimeException e) {
                failure = Failure.of(e);
                try {
                    fail(attempt, failure);
                } catch (UsageGateException unrecorded) {
                    e.addSuppressed(unrecorded);
                    throw e;
                }
                if (retries >= maxRetries || Thread.currentThread().isInterrupted() || !profile.shouldRetry(failure)) {
                    throw e;
                }
            }
            pause(profile, retries, failure);
        }
    }

    void pause(RetryProfile profile, int retriesTaken, Failure failure) {
        Duration delay =
                profile.delay(retriesTaken, failure, ThreadLocalRandom.current().nextDouble(), services.clock());
        try {
            Thread.sleep(delay.toMillis());
        } catch (InterruptedException e) {
            throw CallInterruptedException.restoring(e);
        }
    }
}
