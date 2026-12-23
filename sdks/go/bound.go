package usagegate

import (
	"maps"
	"slices"
	"strings"
	"unicode/utf8"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/measure"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/uuid7"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
	"github.com/Yazeedx0/usagegate/sdks/go/money"
	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
)

const (
	maxTags      = 32
	maxTagLength = 128
	maxName      = wire.NameLimit
	customerTag  = "customer"
)

// Bound is an upper bound for the cost of one attempt. The server computes it from the
// measurements of a request ([RequestBound]), or the caller vouches for it ([ManualBound]).
type Bound struct {
	// Nano is the amount in nano-USD. If the server computes the bound, it is only an estimate
	// here, or 0: the amount is decided at admission, with the prices that are active then.
	Nano     int64
	Provider string
	API      string
	Model    string
	// Requested holds price-relevant request parameters: service_tier, speed and inference_geo.
	// The server needs them to price usage that does not say how it was executed.
	Requested map[string]string
	// Only the server can say that a bound is verified.
	quality     pricing.Quality
	measurement *measure.Measurement
}

// Quality returns the evidence class of the bound.
func (b Bound) Quality() pricing.Quality {
	if b.quality == "" {
		return pricing.Provisional
	}
	return b.quality
}

// ManualBound returns a bound the caller vouches for. It is provisional: strict budgets do not
// accept it, because nothing verifies it.
func ManualBound(nano int64, provider, api, model string) Bound {
	return Bound{Nano: nano, Provider: provider, API: api, Model: model}
}

// RequestBound measures a request, given as its JSON body, for a bound that the server computes at
// admission. It performs no I/O. The server receives sizes and price-relevant parameters, never
// content. A request that cannot be measured is a [*pricing.UnboundedError].
//
// The API decides how the request is read, so provider may be any that offers it, for example
// "groq" with "chat.completions".
func RequestBound(provider, api string, body []byte) (Bound, error) {
	measurement, err := measure.Request(provider, api, body)
	if err != nil {
		return Bound{}, &pricing.UnboundedError{Reasons: []string{err.Error()}}
	}
	return Bound{
		Provider: provider, API: api, Model: measurement.Model, Requested: measurement.Requested, measurement: measurement,
	}, nil
}

// BoundFromQuote returns the bound of a quoted request. The server computes the amount again at
// admission, with the prices that are active then. A quote that did not come from [Client.Quote] is
// a bound the caller vouches for.
func BoundFromQuote(quote *pricing.Quote) Bound {
	bound := ManualBound(quote.HoldNano, quote.Provider, quote.API, quote.ModelRequested)
	bound.Requested = quote.Requested
	if quote.Measurement != nil {
		bound.measurement, bound.quality = quote.Measurement, quote.Quality
	}
	return bound
}

// manual reports whether the caller vouches for the bound.
func (b Bound) manual() bool { return b.measurement == nil }

func (b Bound) validate() error {
	if b.manual() && (b.Nano < 1 || b.Nano > money.MaxBoundNano) {
		return invalid("the bound must be between 1 and %d nano-USD, got %d", int64(money.MaxBoundNano), b.Nano)
	}
	for label, value := range map[string]string{"provider": b.Provider, "api": b.API, "model": b.Model} {
		if !validText(value, maxName) {
			return invalid("the %s of a bound needs 1 to %d characters", label, maxName)
		}
	}
	if m := b.measurement; m != nil && (m.Provider != b.Provider || m.API != b.API || m.Model != b.Model) {
		return invalid("the bound was measured for %s/%s %s, not for %s/%s %s", m.Provider, m.API, m.Model, b.Provider, b.API, b.Model)
	}
	for name, value := range b.Requested {
		if !slices.Contains(requestedAttributes, name) || !wire.IsIdentifier(value) {
			return invalid("requested attribute %q: only %s are supported, with short identifiers as values",
				name, strings.Join(requestedAttributes, ", "))
		}
	}
	return nil
}

// requestedAttributes are the request parameters that decide a price.
var requestedAttributes = []string{"service_tier", "speed", "inference_geo"}

func validText(text string, limit int) bool {
	return text != "" && utf8.ValidString(text) && utf8.RuneCountInString(text) <= limit && !strings.Contains(text, "\x00")
}

// ReserveOptions attributes a reservation to budgets.
type ReserveOptions struct {
	// Tags select the budgets that apply. They are added to [Config].Tags.
	Tags map[string]string
	// Customer is the customer the call is for. It is a pointer so that an empty id, usually a
	// bug in the caller, is an error and not a call without a customer. new("cust-A") sets it.
	Customer *string
	// LogicalCallID groups the reservations of one logical call. It must be a UUIDv7, and is
	// generated if empty.
	LogicalCallID string
}

// identity validates options and returns the effective tags.
func identity(defaults map[string]string, options ReserveOptions) (map[string]string, error) {
	tags := map[string]string{}
	maps.Copy(tags, defaults)
	maps.Copy(tags, options.Tags)
	if options.Customer != nil {
		if !validText(*options.Customer, maxTagLength) {
			return nil, invalid("a customer id needs 1 to %d characters", maxTagLength)
		}
		if existing, present := tags[customerTag]; present && existing != *options.Customer {
			return nil, invalid("the customer tag contradicts the customer id")
		}
		tags[customerTag] = *options.Customer
	}
	if len(tags) > maxTags {
		return nil, invalid("at most %d tags are allowed, got %d", maxTags, len(tags))
	}
	for name, value := range tags {
		if !validText(name, maxTagLength) || !validText(value, maxTagLength) {
			return nil, invalid("tag %q: names and values need 1 to %d characters", name, maxTagLength)
		}
		if value == "*" {
			return nil, invalid("tag %q: the value * is reserved for budget selectors", name)
		}
	}
	if options.LogicalCallID != "" && !uuid7.ValidV7(options.LogicalCallID) {
		return nil, invalid("the logical call id must be a UUIDv7")
	}
	return tags, nil
}
