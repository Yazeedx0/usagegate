// Package pricing describes the bounds that the UsageGate server computes. The prices and the
// rules for counting tokens are on the server; this package has none.
package pricing

import (
	"strings"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/measure"
)

// Quality is the evidence class of a bound.
type Quality string

const (
	// Verified bounds have unexpired evidence for every billable dimension and provider-verified
	// prices. Only these are admissible against strict budgets.
	Verified Quality = "verified"
	// Provisional bounds cover every dimension, but some evidence is unverified or expired.
	Provisional Quality = "provisional"
	// Partial bounds leave at least one billable dimension uncovered.
	Partial Quality = "partial"
)

// UnboundedError reports a request whose cost cannot be bounded well enough to admit it.
type UnboundedError struct {
	Reasons []string
	// Err is the answer of the server, a *usagegate.AdmissionRejectedError. It is nil if the
	// request was refused before it was sent there.
	Err error
}

func (e *UnboundedError) Error() string {
	return "pricing: request has no admissible bound: " + strings.Join(e.Reasons, "; ")
}

func (e *UnboundedError) Unwrap() error { return e.Err }

// Quote is what the server would reserve for one attempt of a request, at the prices that were
// active when it answered.
type Quote struct {
	Provider string
	API      string
	// ModelRequested is the name in the request; Model is the model whose prices apply.
	ModelRequested string
	Model          string
	InputTokens    int64
	OutputTokens   int64
	HoldNano       int64
	Quality        Quality
	// Reasons say why the quality is not [Verified].
	Reasons []string
	// Requested holds the price-relevant request parameters.
	Requested map[string]string
	// Measurement is what the quote was computed from. usagegate.BoundFromQuote needs it.
	Measurement *measure.Measurement
}
