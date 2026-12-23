package usagegate

import (
	"errors"
	"fmt"

	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
)

var (
	// ErrClosed reports the use of a closed client or reservation.
	ErrClosed = errors.New("usagegate: closed")
	// ErrState reports calls in the wrong order, such as settling before an attempt succeeded.
	ErrState = errors.New("usagegate: invalid state")
	// ErrInvalid reports invalid arguments: tags, customer, bound, lease.
	ErrInvalid = errors.New("usagegate: invalid argument")
)

func invalid(format string, args ...any) error {
	return fmt.Errorf("%w: "+format, append([]any{ErrInvalid}, args...)...)
}

var errNotVerified = &pricing.UnboundedError{Reasons: []string{"strict enforcement needs a verified bound"}}

// BudgetExceededError reports that a budget cannot hold the bound. Nothing was dispatched.
type BudgetExceededError struct {
	ReservationID string
	// Node is the id of the budget that denied the call.
	Node          string
	Reason        string
	RequestedNano int64
}

func (e *BudgetExceededError) Error() string {
	return fmt.Sprintf("usagegate: budget %s denied %d nano-USD: %s", e.Node, e.RequestedNano, e.Reason)
}

// AdmissionRejectedError reports a request the server refused for good, for example because of a
// bad API key (401) or an idempotency conflict (409). A refusal because the request has no
// acceptable bound is a [*pricing.UnboundedError] that wraps this error.
type AdmissionRejectedError struct {
	Status  int
	Code    string
	Message string
}

func (e *AdmissionRejectedError) Error() string {
	return fmt.Sprintf("usagegate: admission rejected (HTTP %d, %s): %s", e.Status, e.Code, e.Message)
}

// IncompatibleServerError reports a server that is too old for this SDK. The call was not
// dispatched. The SDK sends measurements and usage reports, and the server computes bounds and
// charges from them, so upgrade the server first and then the SDKs.
type IncompatibleServerError struct {
	// Contract is the missing contract, "measurement" or "report".
	Contract string
}

func (e *IncompatibleServerError) Error() string {
	return fmt.Sprintf("usagegate: the UsageGate server does not support the %s contract that this SDK uses. "+
		"Upgrade the server (it stays compatible with older SDKs), or use the SDK release that belongs to it", e.Contract)
}

// EnforcementUnavailableError reports that the server gave no decision in time. The call was not
// dispatched: this SDK always fails closed.
type EnforcementUnavailableError struct {
	Detail string
	Err    error
}

func (e *EnforcementUnavailableError) Error() string {
	return "usagegate: enforcement unavailable (fail_closed): " + e.Detail
}

func (e *EnforcementUnavailableError) Unwrap() error { return e.Err }

// SpoolError reports that a fact could not be made durable. If it comes from [Client.Reserve] or
// [Reservation.Begin], the call must not be sent.
type SpoolError struct{ Err error }

func (e *SpoolError) Error() string { return "usagegate: spool unavailable: " + e.Err.Error() }

func (e *SpoolError) Unwrap() error { return e.Err }

// UnguardedRequestError reports a provider request that the guard cannot account for. It was not
// sent. See [GuardOptions] for how to allow such requests.
type UnguardedRequestError struct{ Reason string }

func (e *UnguardedRequestError) Error() string {
	return "usagegate: request not sent, because it cannot be metered: " + e.Reason
}
