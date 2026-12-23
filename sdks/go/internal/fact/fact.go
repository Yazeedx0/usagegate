// Package fact builds the immutable facts that a spool ships to POST /v1/ingest. A fact with a usage
// report has wire version 2, and every other one version 1.
//
// The server rejects a whole batch if one fact in it is invalid, so constructors take only data
// that was validated before, and clip provider-supplied text.
package fact

import (
	"maps"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/uuid7"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

// Kind is the type of a fact.
type Kind string

// Kinds of facts this SDK writes.
const (
	AttemptIntent        Kind = "attempt_intent"
	AttemptFinished      Kind = "attempt_finished"
	ReservationSettled   Kind = "reservation_settled"
	ReservationAbandoned Kind = "reservation_abandoned"
	ReservationReleased  Kind = "reservation_released"
)

// Fact is one fact of one reservation. The spool adds its instance id and sequence number.
type Fact struct {
	EventID       string
	ReservationID string
	// Sequence orders the facts of one reservation.
	Sequence   int64
	OccurredAt time.Time
	Kind       Kind
	details    map[string]any
}

// New returns a fact without details, which is complete for [ReservationAbandoned].
func New(kind Kind, reservationID string, sequence int64, at time.Time) Fact {
	return Fact{
		EventID: uuid7.New(), ReservationID: reservationID, Sequence: sequence, OccurredAt: at,
		Kind: kind, details: map[string]any{},
	}
}

// Intent records that an attempt is about to be sent.
func (f Fact) Intent(attemptNo int, intentID string) Fact {
	f.details = map[string]any{"attempt_no": attemptNo, "intent_id": intentID}
	return f
}

// Finish is the result of an attempt. Zero values are left out of the fact.
type Finish struct {
	AttemptNo         int
	IntentID          string
	Outcome           string
	HTTPStatus        int
	ProviderRequestID string
	ErrorClass        string
	// Report is what the provider said about its usage, and Usage what the caller counted. An
	// attempt has at most one of them.
	Report *Report
	Usage  *Usage
}

// Finished records how an attempt ended.
func (f Fact) Finished(result Finish) Fact {
	f.details = map[string]any{
		"attempt_no": result.AttemptNo, "intent_id": result.IntentID, "outcome": result.Outcome,
	}
	if result.HTTPStatus >= 100 && result.HTTPStatus <= 599 {
		f.details["http_status"] = result.HTTPStatus
	}
	if text := wire.Clip(result.ProviderRequestID); text != "" {
		f.details["provider_request_id"] = text
	}
	if text := wire.Clip(result.ErrorClass); text != "" {
		f.details["error_class"] = text
	}
	if result.Usage != nil {
		f.details["usage"] = result.Usage.document()
	}
	if result.Report != nil {
		f.details["v"], f.details["report"] = 2, result.Report.document()
	}
	return f
}

// Settled closes a reservation that dispatched attempts.
func (f Fact) Settled(attempts int, tags map[string]string) Fact {
	f.details = map[string]any{"attempts": attempts, "tags": nonNil(tags)}
	return f
}

// Released carries the evidence that a crashed spool never dispatched a reservation.
func (f Fact) Released(instanceID string, highestLocalSeq int64) Fact {
	f.details = map[string]any{"evidence": map[string]any{
		"spool_instance_id": instanceID, "highest_local_seq": highestLocalSeq,
		"integrity_ok": true, "gap_free": true,
	}}
	return f
}

// Encode returns the canonical JSON of the fact at its position in a spool.
func (f Fact) Encode(instanceID string, localSeq int64) ([]byte, error) {
	document := map[string]any{
		"v": 1, "event_id": f.EventID, "instance_id": instanceID, "local_seq": localSeq,
		"sequence": f.Sequence, "reservation_id": f.ReservationID,
		"occurred_at": Timestamp(f.OccurredAt), "kind": string(f.Kind),
	}
	maps.Copy(document, f.details)
	return canonical.Encode(document)
}

// Report is reported usage with what the server needs to price it.
type Report struct {
	*usage.Report
	ModelRequested string
	Requested      map[string]string
	OccurredAt     time.Time
	// SDK is the name and version of the SDK that read the answer.
	SDK string
}

func (r *Report) document() map[string]any {
	document := r.Document()
	maps.Copy(document, map[string]any{
		"v": 1, "model_requested": r.ModelRequested, "requested": nonNil(r.Requested),
		"occurred_at": Timestamp(r.OccurredAt), "sdk": r.SDK,
	})
	return document
}

// Usage is usage that the caller counted, with what the server needs to price it.
type Usage struct {
	usage.Record
	ModelRequested string
	Requested      map[string]string
	OccurredAt     time.Time
}

func (u *Usage) document() map[string]any {
	var model any
	if name := wire.Clip(u.Model); name != "" && name == u.Model {
		model = name // a clipped model name would be a different model
	}
	unknown := u.Unknown
	if unknown == nil {
		unknown = []string{}
	}
	return map[string]any{
		"provider": u.Provider, "api": u.API, "model_requested": u.ModelRequested, "model": model,
		"status": string(u.Status), "confirmed": quantities(u.Confirmed), "lower_bounds": quantities(u.LowerBounds),
		"estimated": map[string]any{}, "unknown": unknown, "attributes": nonNil(u.Attributes),
		"requested": nonNil(u.Requested), "occurred_at": Timestamp(u.OccurredAt), "source": u.Source,
	}
}

func quantities(values usage.Quantities) map[string]int64 {
	if values == nil {
		return map[string]int64{}
	}
	return values
}

func nonNil(values map[string]string) map[string]string {
	if values == nil {
		return map[string]string{}
	}
	return values
}

// Timestamp formats a time the way every SDK does: UTC with an explicit offset, and microseconds
// only if there are any.
func Timestamp(at time.Time) string {
	at = at.UTC()
	if at.Nanosecond()/1000 == 0 {
		return at.Format("2006-01-02T15:04:05+00:00")
	}
	return at.Format("2006-01-02T15:04:05.000000+00:00")
}
