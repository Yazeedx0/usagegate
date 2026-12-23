package usagegate

import (
	"context"
	"errors"
	"fmt"
	"math/rand/v2"
	"sync"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/fact"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/uuid7"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

// extendBefore is how close to its deadline a reservation is extended before the next attempt.
const extendBefore = 30 * time.Second

// Reservation is an admitted hold for one logical call. Always call [Reservation.Close], usually
// with defer; it does nothing after [Reservation.Settle]. Methods are safe for concurrent use.
type Reservation struct {
	client        *Client
	id            string
	logicalCallID string
	tags          map[string]string
	bound         Bound // of one attempt, as admitted

	mu        sync.Mutex
	closed    bool
	hold      int64
	committed int64 // bounds of the attempts that may have been billed
	deadline  *time.Time
	attempts  []*Attempt
	sequence  int64
}

// Attempt is one dispatch to the provider. Its intent is durable, so it counts as possibly billed
// until it is reported otherwise.
type Attempt struct {
	// Number counts the attempts of the reservation from 1.
	Number      int
	reservation *Reservation
	intentID    string
	outcome     Outcome // "" until known
	succeeded   bool
}

// Reserve admits one call: it holds bound on every budget that matches the tags. A denial is a
// [*BudgetExceededError]. If the server does not decide in time, the call must not be sent, and
// Reserve returns an [*EnforcementUnavailableError].
func (c *Client) Reserve(ctx context.Context, bound Bound, options ReserveOptions) (*Reservation, error) {
	return c.reserve(ctx, bound, options, c.config.Strict)
}

func (c *Client) reserve(ctx context.Context, bound Bound, options ReserveOptions, strict bool) (*Reservation, error) {
	if err := bound.validate(); err != nil {
		return nil, err
	}
	if strict && bound.manual() {
		return nil, errNotVerified
	}
	tags, err := identity(c.config.Tags, options)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	r := &Reservation{client: c, id: uuid7.New(), logicalCallID: options.LogicalCallID, tags: tags, bound: bound}
	if r.logicalCallID == "" {
		r.logicalCallID = uuid7.New()
	}
	// From here on the server may hold budget for this id. If the process dies, its successor
	// finds the id in the spool and proves that nothing was dispatched.
	if err := c.spool.Track(r.id); err != nil {
		return nil, spoolError(err)
	}
	result, err := c.admission.admit(ctx, admissionRequest{
		reservationID: r.id, logicalCallID: r.logicalCallID, tags: tags, bound: bound, strict: strict,
		lease: c.config.Lease, customer: options.Customer,
	})
	if err == nil && !bound.manual() {
		r.bound.Nano, r.bound.quality = int64(*result.Bound), result.Quality
	}
	if err == nil && result.denied() {
		err = result.refusal(r.id, r.bound.Nano)
	}
	if err != nil {
		return nil, errors.Join(undecided(err), r.Close())
	}
	r.hold, r.deadline = int64(*result.Hold), result.Deadline
	return r, nil
}

func undecided(err error) error {
	if errors.Is(err, errUndecided) {
		return &EnforcementUnavailableError{Detail: err.Error(), Err: err}
	}
	return err
}

func spoolError(err error) error {
	if err == nil {
		return nil
	}
	return &SpoolError{Err: err}
}

// ID returns the reservation id.
func (r *Reservation) ID() string { return r.id }

// LogicalCallID returns the id shared by all reservations of one logical call.
func (r *Reservation) LogicalCallID() string { return r.logicalCallID }

// Bound returns the bound of one attempt, as the server computed it at admission. A [ManualBound]
// is returned unchanged.
func (r *Reservation) Bound() Bound { return r.bound }

// HoldNano returns the amount currently held.
func (r *Reservation) HoldNano() int64 {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.hold
}

func (r *Reservation) fact(kind fact.Kind) fact.Fact {
	r.sequence++
	return fact.New(kind, r.id, r.sequence, r.client.now())
}

// Begin starts an attempt. It extends the reservation if it is about to expire, tops it up if
// earlier attempts may already have used the hold, and makes the dispatch intent durable. Send the
// request only if Begin returns no error, and then report the result with [Attempt.Succeed] or
// [Attempt.Fail].
func (r *Reservation) Begin(ctx context.Context) (*Attempt, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	switch last := r.last(); {
	case r.closed:
		return nil, fmt.Errorf("%w: reservation %s", ErrClosed, r.id)
	case last != nil && last.succeeded:
		return nil, fmt.Errorf("%w: an attempt already succeeded, settle the reservation", ErrState)
	case last != nil && last.outcome == "":
		return nil, fmt.Errorf("%w: the previous attempt is not finished", ErrState)
	case len(r.attempts) >= maxAttempts:
		return nil, fmt.Errorf("%w: a reservation has at most %d attempts", ErrState, maxAttempts)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r.deadline != nil && r.deadline.Sub(r.client.now()) < extendBefore {
		if err := r.extend(ctx, r.client.config.Lease); err != nil {
			return nil, err
		}
	}
	if missing := r.bound.Nano - (r.hold - r.committed); missing > 0 {
		if err := r.topUp(ctx, missing); err != nil {
			return nil, err
		}
	}
	attempt := &Attempt{Number: len(r.attempts) + 1, reservation: r, intentID: uuid7.New()}
	intent := r.fact(fact.AttemptIntent).Intent(attempt.Number, attempt.intentID)
	if err := r.client.spool.Append(intent); err != nil {
		return nil, spoolError(err)
	}
	r.attempts = append(r.attempts, attempt)
	r.committed += r.bound.Nano
	return attempt, nil
}

func (r *Reservation) last() *Attempt {
	if len(r.attempts) == 0 {
		return nil
	}
	return r.attempts[len(r.attempts)-1]
}

// Extend keeps the reservation alive for lease from now, for calls longer than [Config].Lease.
func (r *Reservation) Extend(ctx context.Context, lease time.Duration) error {
	if err := validateLease(lease); err != nil {
		return err
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return fmt.Errorf("%w: reservation %s", ErrClosed, r.id)
	}
	return r.extend(ctx, lease)
}

func (r *Reservation) extend(ctx context.Context, lease time.Duration) error {
	result, err := r.client.admission.extend(ctx, r.id, lease)
	if err != nil {
		return undecided(err)
	}
	if result.denied() {
		return result.refusal(r.id, 0)
	}
	if result.Deadline != nil {
		r.deadline = result.Deadline
	}
	return nil
}

// TopUp adds nano to the hold. Begin does this by itself when an attempt needs it.
func (r *Reservation) TopUp(ctx context.Context, nano int64) error {
	if nano < 1 {
		return invalid("a top-up needs a positive amount")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return fmt.Errorf("%w: reservation %s", ErrClosed, r.id)
	}
	return r.topUp(ctx, nano)
}

func (r *Reservation) topUp(ctx context.Context, nano int64) error {
	result, err := r.client.admission.topUp(ctx, r.id, uuid7.New(), nano)
	if err != nil {
		return undecided(err)
	}
	if result.denied() {
		return result.refusal(r.id, nano)
	}
	r.hold = int64(*result.Hold)
	if result.Deadline != nil {
		r.deadline = result.Deadline
	}
	return nil
}

// Succeed reports that the provider answered. The usage follows with [Reservation.Settle].
func (a *Attempt) Succeed() error {
	a.reservation.mu.Lock()
	defer a.reservation.mu.Unlock()
	if err := a.open(); err != nil {
		return err
	}
	a.succeeded, a.outcome = true, Uncertain
	return nil
}

// open checks that the attempt can still be reported. The caller holds the mutex.
func (a *Attempt) open() error {
	if a.reservation.closed {
		return fmt.Errorf("%w: reservation %s", ErrClosed, a.reservation.id)
	}
	if a.outcome != "" {
		return fmt.Errorf("%w: the attempt is already finished", ErrState)
	}
	return nil
}

// Fail durably reports a failed attempt and returns what its error proves about the cost.
func (a *Attempt) Fail(err error) (Outcome, error) { return a.fail(inspect(err)) }

func (a *Attempt) fail(failure Failure) (Outcome, error) {
	r := a.reservation
	r.mu.Lock()
	defer r.mu.Unlock()
	if err := a.open(); err != nil {
		return "", err
	}
	a.outcome = classify(failure, r.bound.Provider, r.bound.API, r.client.nonBillable, r.client.now())
	if a.outcome == NotDispatched || a.outcome == RejectedUnbilled {
		r.committed -= r.bound.Nano
	}
	return a.outcome, spoolError(r.client.spool.Append(r.fact(fact.AttemptFinished).Finished(fact.Finish{
		AttemptNo: a.Number, IntentID: a.intentID, Outcome: string(a.outcome), HTTPStatus: failure.Status,
		ProviderRequestID: failure.RequestID, ErrorClass: failure.Type,
	})))
}

// Settlement is the evidence for the successful attempt. Without Report and Usage the cost is
// uncertain, not zero.
type Settlement struct {
	// Report is what the provider answered, for an API that package usage can read.
	Report *usage.Report
	// Usage is what the caller counted, for every other API. Set only one of them.
	Usage      *usage.Record
	HTTPStatus int
	RequestID  string
}

// Settle durably records the usage of the successful attempt and closes the reservation. It works
// without the server: the spool ships the facts.
func (r *Reservation) Settle(settlement Settlement) (Outcome, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return "", fmt.Errorf("%w: reservation %s", ErrClosed, r.id)
	}
	last := r.last()
	if last == nil || !last.succeeded {
		return "", fmt.Errorf("%w: settling needs a successful attempt", ErrState)
	}
	report, record := settlement.Report, settlement.Usage
	if report != nil && record != nil {
		return "", invalid("a settlement has a usage report or a usage record, not both")
	}
	if record != nil {
		if err := record.Validate(); err != nil {
			return "", err
		}
	}
	outcome := Uncertain
	finish := fact.Finish{
		AttemptNo: last.Number, IntentID: last.intentID, HTTPStatus: settlement.HTTPStatus, ProviderRequestID: settlement.RequestID,
	}
	// Evidence about another call proves nothing about this one.
	switch {
	case report != nil && report.Provider() == r.bound.Provider && report.API() == r.bound.API:
		outcome = Reported
		finish.Report = &fact.Report{
			Report: report, ModelRequested: r.bound.Model, Requested: r.bound.Requested, OccurredAt: r.client.now(), SDK: sdkName,
		}
	case record != nil && record.Provider == r.bound.Provider && record.API == r.bound.API:
		outcome = usageOutcome(record)
		finish.Usage = &fact.Usage{
			Record: *record, ModelRequested: r.bound.Model, Requested: r.bound.Requested, OccurredAt: r.client.now(),
		}
	}
	finish.Outcome = string(outcome)
	return outcome, r.finish(r.fact(fact.AttemptFinished).Finished(finish))
}

// finish closes the reservation. If the facts cannot be stored it stays closed: its intent is
// durable, so the server ends up with an uncertain charge and never with a free one.
func (r *Reservation) finish(facts ...fact.Fact) error {
	r.closed = true
	facts = append(facts, r.fact(fact.ReservationSettled).Settled(len(r.attempts), r.tags))
	return spoolError(r.client.spool.Append(facts...))
}

// Close ends the reservation. Without attempts, the hold is released with proof that nothing was
// dispatched. Otherwise the attempts are settled as reported, and an unreported one as uncertain.
func (r *Reservation) Close() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return nil
	}
	last := r.last()
	if last == nil {
		r.closed = true
		return spoolError(r.client.spool.Append(r.fact(fact.ReservationAbandoned)))
	}
	if last.succeeded || last.outcome == "" {
		return r.finish(r.fact(fact.AttemptFinished).Finished(fact.Finish{
			AttemptNo: last.Number, IntentID: last.intentID, Outcome: string(Uncertain),
		}))
	}
	return r.finish()
}

// RetryOptions configures [Reservation.Run].
type RetryOptions struct {
	// Profile defaults to [NoRetry].
	Profile    RetryProfile
	MaxRetries int
}

// Run calls send until it succeeds or its error is not retryable. Each call is a new attempt with
// its own durable intent, so send must dispatch at most one provider request, without retries of
// its own. After Run returns nil, record the usage with [Reservation.Settle].
func (r *Reservation) Run(ctx context.Context, options RetryOptions, send func(context.Context, *Attempt) error) error {
	if options.MaxRetries < 0 || options.MaxRetries >= maxAttempts {
		return invalid("MaxRetries must be between 0 and %d", maxAttempts-1)
	}
	for retries := 0; ; retries++ {
		attempt, err := r.Begin(ctx)
		if err != nil {
			return err
		}
		err = send(ctx, attempt)
		if err == nil {
			return attempt.Succeed()
		}
		failure := inspect(err)
		if _, spoolErr := attempt.fail(failure); spoolErr != nil {
			return errors.Join(err, spoolErr)
		}
		if ctx.Err() != nil || retries >= options.MaxRetries || !options.Profile.shouldRetry(failure) {
			return err
		}
		if err := sleep(ctx, options.Profile.delay(retries, failure, rand.Float64())); err != nil {
			return err
		}
	}
}
