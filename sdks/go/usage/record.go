// Package usage describes the usage of a provider call to the UsageGate server.
//
// A [Report] carries the counters of a provider whose API is known, and the server interprets
// them. A [Record] is for every other provider: the caller states quantities of billable
// dimensions. In both, unknown usage stays distinguishable from confirmed zero usage.
package usage

import (
	"errors"
	"fmt"
)

// Status is the evidence class of a [Record].
type Status string

const (
	// Complete usage is final and provider-reported: it can be settled exactly.
	Complete Status = "complete"
	// Partial usage proves at least LowerBounds; the rest is unknown.
	Partial Status = "partial"
	// Missing usage proves nothing. It never means zero.
	Missing Status = "missing"
)

// Quantities maps a billable dimension to a non-negative count.
type Quantities map[string]int64

// Record is the usage of one provider attempt as the caller counted it. Dimensions are exclusive: a
// token counts in one of them only, so cached input tokens are not input tokens too.
type Record struct {
	Provider string
	API      string
	// Model is the model the provider reported, or "" if it reported none.
	Model  string
	Status Status
	// Confirmed holds final provider-reported quantities.
	Confirmed Quantities
	// LowerBounds holds provider-reported quantities that may still have grown.
	LowerBounds Quantities
	// Unknown names the dimensions whose final quantity is not known.
	Unknown []string
	// Attributes are executed price-relevant attributes, such as service_tier.
	Attributes map[string]string
	// Source says which part of the response the usage came from.
	Source string
	// Notes explain attribution decisions. They are not sent to the server.
	Notes []string
}

// ErrInvalid reports a [Record] that contradicts itself or names an unknown dimension.
var ErrInvalid = errors.New("invalid usage")

var dimensions = func() map[string]bool {
	known := map[string]bool{
		"input.cache_write.text":         true,
		"input.cache_write_5m.text":      true,
		"input.cache_write_30m.text":     true,
		"input.cache_write_1h.text":      true,
		"input.cache_write_12h.text":     true,
		"output.reasoning":               true,
		"tool.web_search.calls":          true,
		"tool.web_fetch.calls":           true,
		"tool.file_search.calls":         true,
		"tool.code_interpreter.sessions": true,
		"tool.image_generation.calls":    true,
		"storage.cache.token_hours":      true,
	}
	for _, modality := range []string{"text", "audio", "image", "video"} {
		for _, prefix := range []string{"input.", "input.cache_read.", "input.tool.", "output."} {
			known[prefix+modality] = true
		}
	}
	return known
}()

// KnownDimension reports whether name is a billable dimension of the UsageGate contract.
func KnownDimension(name string) bool { return dimensions[name] }

// Validate checks the consistency rules between status and quantities.
func (r Record) Validate() error {
	for label, quantities := range map[string]Quantities{"confirmed": r.Confirmed, "lower bound": r.LowerBounds} {
		for dimension, quantity := range quantities {
			if !KnownDimension(dimension) {
				return fmt.Errorf("%w: unknown billable dimension %q", ErrInvalid, dimension)
			}
			if quantity < 0 {
				return fmt.Errorf("%w: %s %s is negative", ErrInvalid, label, dimension)
			}
		}
	}
	for _, dimension := range r.Unknown {
		if !KnownDimension(dimension) {
			return fmt.Errorf("%w: unknown billable dimension %q", ErrInvalid, dimension)
		}
	}
	for dimension := range r.Confirmed {
		if _, both := r.LowerBounds[dimension]; both {
			return fmt.Errorf("%w: %s is both confirmed and a lower bound", ErrInvalid, dimension)
		}
	}
	switch r.Status {
	case Complete:
		if len(r.LowerBounds) > 0 || len(r.Unknown) > 0 {
			return fmt.Errorf("%w: complete usage carries lower bounds or unknown dimensions", ErrInvalid)
		}
	case Partial:
		if len(r.LowerBounds) == 0 && len(r.Unknown) == 0 {
			return fmt.Errorf("%w: partial usage names no lower bound or unknown dimension", ErrInvalid)
		}
	case Missing:
		if len(r.Confirmed) > 0 || len(r.LowerBounds) > 0 {
			return fmt.Errorf("%w: missing usage carries quantities", ErrInvalid)
		}
	default:
		return fmt.Errorf("%w: status %q", ErrInvalid, r.Status)
	}
	return nil
}
