package usage

import (
	"encoding/json"
	"fmt"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
)

// maxCount limits the small counts of a report.
const maxCount = 1_000_000

// Report is what a provider said about the usage of one attempt: its own counters, without content
// and without interpretation. The server decides what the counters mean and which of them overlap.
// [FromResponse] and [Stream] make reports.
type Report struct {
	provider, api, protocol string

	model       string
	usage       map[string]any // nil if there was none, or it could not be read
	serviceTier string
	status      string
	items       map[string]int64 // output items by type: some are billed per call
	unreadable  int64            // events or usage objects that could not be read
	stream      *streamEnd
}

// streamEnd holds observations. Whether the usage is final follows from them, on the server.
type streamEnd struct {
	interrupted bool // the caller stopped reading, or the connection broke
	errored     bool // the provider sent an error event
	ended       bool // the provider said that the generation is over
	totals      bool // the usage that arrived last covers the whole generation
}

// Provider returns the provider that was called.
func (r *Report) Provider() string { return r.provider }

// API returns the API that was called.
func (r *Report) API() string { return r.api }

// Model returns the model the provider reported, or "".
func (r *Report) Model() string { return r.model }

// Counters returns the usage object of the provider, reduced to its counters: int64, decimal
// numbers as strings, bool, and short identifiers such as a service tier. It is nil if the
// provider reported no usage or it could not be read, which never means zero. Do not change it.
func (r *Report) Counters() map[string]any { return r.usage }

// Unreadable counts the events and usage objects that could not be read.
func (r *Report) Unreadable() int64 { return r.unreadable }

// Document returns the report as the server receives it.
func (r *Report) Document() map[string]any {
	var stream, counters any
	if r.stream != nil {
		stream = map[string]any{
			"interrupted": r.stream.interrupted, "errored": r.stream.errored, "ended": r.stream.ended, "totals": r.stream.totals,
		}
	}
	if r.usage != nil {
		counters = r.usage
	}
	return map[string]any{
		"provider": r.provider, "api": r.api, "protocol": r.protocol, "model": orNull(r.model),
		"usage": counters, "service_tier": orNull(r.serviceTier), "status": orNull(r.status), "items": r.items,
		"unreadable": min(r.unreadable, maxCount), "stream": stream, "batch": false, "ignored": []string{},
	}
}

func orNull(text string) any {
	if text == "" {
		return nil
	}
	return text
}

// FromResponse reports the usage of a complete JSON response that was not streamed. A response
// that cannot be read gives a report without counters: its cost is unknown, and not zero. The
// error is for an API that this package does not know.
//
// The provider may be any that offers the API, for example "groq" with [ChatCompletions].
func FromResponse(provider, api string, body []byte) (*Report, error) {
	reader, err := newReader(provider, api)
	if err != nil {
		return nil, err
	}
	reader.respond(body)
	return reader.reported(), nil
}

// Stream collects the usage of one provider stream. It keeps counters and metadata only, never
// generated content. It is not safe for concurrent use.
type Stream struct {
	reader reader
	report *Report
}

// NewStream returns a collector for the streaming variant of an API.
func NewStream(provider, api string) (*Stream, error) {
	reader, err := newReader(provider, api)
	if err != nil {
		return nil, err
	}
	if api == Embeddings {
		return nil, fmt.Errorf("usage: %s/%s has no streaming variant", provider, api)
	}
	return &Stream{reader: reader}, nil
}

// Feed adds one stream event, given as its JSON document. An event that cannot be read is counted,
// not fatal: the server then does not take the usage as final.
func (s *Stream) Feed(event []byte) {
	if s.report == nil {
		s.reader.consume(event)
	}
}

// Drop counts an event that could not be read at all, for example because it was too large.
func (s *Stream) Drop() {
	if s.report == nil {
		s.reader.reported().unreadable++
	}
}

// Finish returns the report. Set interrupted if the stream ended before its normal end. Later
// calls return the first result.
func (s *Stream) Finish(interrupted bool) *Report {
	if s.report == nil {
		s.report = s.reader.reported()
		end := s.reader.end()
		end.interrupted = interrupted
		s.report.stream = &end
	}
	return s.report
}

// reader knows where one API puts its usage, in a response or in the events of a stream.
type reader interface {
	respond(body []byte)
	consume(event []byte)
	reported() *Report
	end() streamEnd
}

// collected is the state that every reader shares.
type collected struct {
	report Report
	streamEnd
}

func (c *collected) reported() *Report { return &c.report }

func (c *collected) end() streamEnd { return c.streamEnd }

func (c *collected) unreadable() { c.report.unreadable++ }

func (c *collected) nameModel(names ...text) {
	for _, name := range names {
		if c.report.model == "" {
			c.report.model = wire.Clip(string(name))
		}
	}
}

// snapshot takes a usage object and reports whether there was a readable one. Usage objects are
// snapshots of the whole answer, never deltas, so a later one replaces the earlier.
func (c *collected) snapshot(raw json.RawMessage) bool {
	if absent(raw) {
		return false
	}
	usage, err := project(raw)
	if err != nil {
		c.unreadable()
		return false
	}
	c.report.usage = usage
	return true
}
