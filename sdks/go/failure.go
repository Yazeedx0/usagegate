package usagegate

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"slices"
	"sync"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/data"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

// Outcome is what is known about the cost of one attempt.
type Outcome string

const (
	// Reported outcomes have a [usage.Report]. The server decides what it proves: the exact cost,
	// a part of it, or nothing.
	Reported Outcome = "reported"
	// Exact outcomes have a complete [usage.Record] of the caller.
	Exact Outcome = "exact"
	// LowerBound outcomes have a [usage.Record] that proves a part of the cost.
	LowerBound Outcome = "lower_bound"
	// Uncertain outcomes may have been billed; the cost is unknown.
	Uncertain Outcome = "uncertain"
	// NotDispatched attempts provably never reached the provider.
	NotDispatched Outcome = "not_dispatched"
	// RejectedUnbilled attempts were refused in a way that is verified to be free.
	RejectedUnbilled Outcome = "rejected_unbilled"
)

func usageOutcome(record *usage.Record) Outcome {
	switch {
	case record.Status == usage.Complete && len(record.Confirmed) > 0:
		return Exact
	case len(record.Confirmed) > 0 || len(record.LowerBounds) > 0:
		return LowerBound
	default:
		return Uncertain
	}
}

// Failure describes a failed attempt. It holds metadata only, never message texts.
type Failure struct {
	// Status is the HTTP status, or 0 if no response arrived.
	Status int
	Header http.Header
	// Transport is set if the connection failed or timed out.
	Transport bool
	// PreConnect is set if no connection was ever established, so nothing can have been billed.
	PreConnect bool
	// Type is the provider's error type, or a class such as "timeout".
	Type      string
	RequestID string
}

// ProviderError lets a [Reservation.Run] callback report an HTTP error response. Other errors are
// classified by their type; an unknown error counts as uncertain and is not retried.
type ProviderError struct {
	Failure
	Err error
}

func (e *ProviderError) Error() string {
	if e.Err != nil {
		return e.Err.Error()
	}
	return fmt.Sprintf("provider error (HTTP %d, %s)", e.Status, e.Type)
}

func (e *ProviderError) Unwrap() error { return e.Err }

func inspect(err error) Failure {
	var provider *ProviderError
	if errors.As(err, &provider) {
		return provider.Failure
	}
	if errors.Is(err, context.Canceled) {
		return Failure{Type: "canceled"}
	}
	if failedToDial(err) {
		return Failure{Transport: true, PreConnect: true, Type: "connect_failed"}
	}
	var network net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &network) && network.Timeout()) {
		return Failure{Transport: true, Type: "timeout"}
	}
	if network != nil || errors.Is(err, errConnection) {
		return Failure{Transport: true, Type: "connection_error"}
	}
	return Failure{Type: fmt.Sprintf("%T", err)}
}

// errConnection marks errors that came out of a transport.
var errConnection = errors.New("connection error")

// failedToDial reports whether err proves that no connection existed. The guard sends attempts
// that net/http cannot replay, so a dial error is not the tail of an earlier, delivered request.
func failedToDial(err error) bool {
	for err != nil {
		var operation *net.OpError
		if !errors.As(err, &operation) {
			return false
		}
		if operation.Op == "dial" {
			return true
		}
		err = operation.Err
	}
	return false
}

// NonBillable is one verified kind of provider error that is never billed.
type NonBillable struct {
	Provider   string    `json:"provider"`
	API        string    `json:"api"`
	HTTPStatus int       `json:"http_status"`
	ErrorType  string    `json:"error_type"`
	VerifiedAt time.Time `json:"verified_at"`
	ExpiresAt  time.Time `json:"expires_at"`
}

// builtinNonBillable is the shared registry. It is empty until experiments verify an entry.
var builtinNonBillable = sync.OnceValues(func() ([]NonBillable, error) {
	var document struct{ Entries []NonBillable }
	err := json.Unmarshal(data.NonBillable, &document)
	return document.Entries, err
})

func classify(failure Failure, provider, api string, registry []NonBillable, at time.Time) Outcome {
	if failure.PreConnect && failure.Status == 0 {
		return NotDispatched
	}
	if failure.Status != 0 && slices.ContainsFunc(registry, func(entry NonBillable) bool {
		return entry.Provider == provider && entry.API == api && entry.HTTPStatus == failure.Status &&
			entry.ErrorType == failure.Type && !at.Before(entry.VerifiedAt) && at.Before(entry.ExpiresAt)
	}) {
		return RejectedUnbilled
	}
	return Uncertain
}
