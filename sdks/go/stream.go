package usagegate

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sync"

	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

// maxEventBytes limits the memory for one server-sent event. A larger event still reaches the
// caller, but its usage counts as unknown.
const maxEventBytes = 32 << 20

// streamBody passes a server-sent event stream through and reads the usage on the way. It settles
// the call exactly once: at the end of the stream, at a read error, or when it is closed.
type streamBody struct {
	body     io.ReadCloser
	exchange *exchange
	response *http.Response

	mu      sync.Mutex
	parser  eventParser
	usage   *usage.Stream // nil if the API has no stream
	opaque  bool          // the events cannot be read
	settled bool
}

func newStreamBody(body io.ReadCloser, call *exchange, response *http.Response) io.ReadCloser {
	s := &streamBody{body: body, exchange: call, response: response}
	stream, err := usage.NewStream(call.provider, call.api)
	if err != nil {
		call.report(err)
		return s
	}
	s.usage = stream
	s.parser = eventParser{event: stream.Feed, oversized: stream.Drop}
	if encoding := contentEncoding(response); encoding != "" {
		call.report(fmt.Errorf("usage of reservation %s is unknown: the stream is %s-encoded", call.reservation.id, encoding))
		stream.Drop()
		s.opaque = true
	}
	return s
}

func (s *streamBody) Read(p []byte) (int, error) {
	n, err := s.body.Read(p)
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.settled {
		return n, err
	}
	if s.usage != nil && !s.opaque {
		s.parser.write(p[:n])
	}
	if err != nil {
		s.settle(!errors.Is(err, io.EOF))
	}
	return n, err
}

func (s *streamBody) Close() error {
	err := s.body.Close()
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.settled {
		s.settle(true)
	}
	return err
}

func (s *streamBody) settle(interrupted bool) {
	s.settled = true
	var report *usage.Report
	if s.usage != nil {
		if !interrupted {
			s.parser.end()
		}
		report = s.usage.Finish(interrupted)
	}
	s.exchange.settle(s.response, report)
}

// eventParser splits a server-sent event stream into the data of its events. It holds one event at
// a time.
type eventParser struct {
	event     func([]byte)
	oversized func()

	started bool // the byte order mark was handled
	lastCR  bool // a line feed directly after this carriage return ends no line
	line    []byte
	data    []byte
	hasData bool
	skip    bool // the current event is too large
}

func (p *eventParser) write(chunk []byte) {
	for len(chunk) > 0 {
		if p.lastCR {
			p.lastCR = false
			if chunk[0] == '\n' {
				chunk = chunk[1:]
				continue
			}
		}
		end := bytes.IndexAny(chunk, "\r\n")
		if end < 0 {
			p.keep(chunk)
			return
		}
		p.keep(chunk[:end])
		p.lastCR = chunk[end] == '\r'
		chunk = chunk[end+1:]
		p.endLine()
	}
}

func (p *eventParser) keep(part []byte) {
	if len(part) == 0 {
		return
	}
	if p.skip || len(p.line)+len(p.data)+len(part) > maxEventBytes {
		p.skip = true
		// Non-empty, so that the rest of the line is not mistaken for the end of the event.
		p.line, p.data = append(p.line[:0], ':'), nil
		return
	}
	p.line = append(p.line, part...)
}

func (p *eventParser) endLine() {
	line := p.line
	p.line = p.line[:0]
	if !p.started {
		p.started = true
		line = bytes.TrimPrefix(line, []byte("\uFEFF"))
	}
	if len(line) == 0 {
		p.dispatch()
		return
	}
	name, value, _ := bytes.Cut(line, []byte(":"))
	if p.skip || string(name) != "data" {
		return
	}
	if p.hasData {
		p.data = append(p.data, '\n')
	}
	p.data = append(p.data, bytes.TrimPrefix(value, []byte(" "))...)
	p.hasData = true
}

func (p *eventParser) dispatch() {
	switch {
	case p.skip:
		p.oversized()
	case p.hasData && string(p.data) != "[DONE]":
		p.event(p.data)
	}
	p.data, p.hasData, p.skip = p.data[:0], false, false
}

// end handles the last event of a stream that ends without a blank line.
func (p *eventParser) end() {
	if len(p.line) > 0 {
		p.endLine()
	}
	p.dispatch()
}
