package usagegate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"mime"
	"net/http"
	"strconv"
	"strings"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/measure"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

const maxErrorBody = 1 << 20

// GuardOptions configures [Client.Middleware] and [Client.Transport].
type GuardOptions struct {
	// Hosts maps additional hosts ("name" or "name:port") to the provider whose API and prices
	// they use: "openai" or "anthropic". api.openai.com and api.anthropic.com are known.
	Hosts map[string]string
	// MaxRetries is the number of retries after the first attempt. 0 means 2, like the official
	// SDKs; a negative value disables retries.
	MaxRetries int
	// Unmetered allows requests the guard would otherwise refuse, such as batches, files or
	// token counting. It is asked only about requests that the guard cannot meter. UsageGate
	// does not see the cost of what it allows.
	Unmetered func(*http.Request) bool
}

// Call customizes one guarded call. Attach it to the request context with [WithCall].
type Call struct {
	ReserveOptions
	// Bound replaces the bound that the server computes from the request, for requests it cannot
	// bound, such as image inputs or server-side tools. Its provider, API and model must match the
	// request.
	Bound *Bound
	// Strict refuses the call unless its bound is verified, as [Config].Strict does.
	Strict bool
	// OnSettled is called once when the call is settled. For a stream that is when its body ends
	// or is closed. It must not block.
	OnSettled func(Settled)
}

// Settled reports the end of a guarded call whose provider answered.
type Settled struct {
	ReservationID string
	Outcome       Outcome
	// Report is what the provider said about the usage. It is nil if the response broke off.
	Report *usage.Report
}

type callKey struct{}

// WithCall returns a context for guarded requests that carries call.
func WithCall(ctx context.Context, call Call) context.Context {
	return context.WithValue(ctx, callKey{}, call)
}

// Next sends a request. It has the shape the official SDKs give to middleware.
type Next = func(*http.Request) (*http.Response, error)

// Middleware returns the guard in the shape of option.Middleware of openai-go and
// anthropic-sdk-go. Turn off the retries of the SDK (option.WithMaxRetries(0)), or use the
// ugopenai and uganthropic modules, which do: with SDK retries on, every retry is a new logical
// call with its own reservation.
//
// The guard reads and measures the whole request body, reserves the worst-case cost that the server
// computes from the sizes, and repeats failed attempts itself. Responses keep their native form.
// Streams pass through unbuffered; they are settled when the body ends or is closed, so always
// close them.
func (c *Client) Middleware(options GuardOptions) func(*http.Request, Next) (*http.Response, error) {
	hosts := map[string]string{"api.openai.com": usage.OpenAI, "api.anthropic.com": usage.Anthropic}
	for host, provider := range options.Hosts {
		hosts[strings.ToLower(host)] = provider
	}
	guard := &guard{client: c, hosts: hosts, options: options}
	return guard.handle
}

// Transport wraps base (default: [http.DefaultTransport]) with the guard, for use as the Transport
// of an http.Client. See [Client.Middleware].
func (c *Client) Transport(base http.RoundTripper, options GuardOptions) http.RoundTripper {
	if base == nil {
		base = http.DefaultTransport
	}
	return &transport{handle: c.Middleware(options), next: base.RoundTrip}
}

type transport struct {
	handle func(*http.Request, Next) (*http.Response, error)
	next   Next
}

func (t *transport) RoundTrip(request *http.Request) (*http.Response, error) {
	return t.handle(request, t.next)
}

type guard struct {
	client  *Client
	hosts   map[string]string
	options GuardOptions
}

// apis maps the last path segments of the metered endpoints to API names.
var apis = map[string][]struct{ suffix, api string }{
	usage.OpenAI: {
		{"/chat/completions", usage.ChatCompletions}, {"/responses", usage.Responses}, {"/embeddings", usage.Embeddings},
	},
	usage.Anthropic: {{"/messages", usage.Messages}},
}

var profiles = map[string]RetryProfile{usage.OpenAI: OpenAIRetry, usage.Anthropic: AnthropicRetry}

// target identifies the metered API of a request.
func (g *guard) target(request *http.Request) (provider, api string, err error) {
	provider, known := g.hosts[strings.ToLower(request.URL.Host)]
	if !known {
		return "", "", &UnguardedRequestError{Reason: fmt.Sprintf("host %q is not mapped to a provider in GuardOptions.Hosts", request.URL.Host)}
	}
	if request.Method == http.MethodPost {
		for _, endpoint := range apis[provider] {
			if strings.HasSuffix(strings.TrimSuffix(request.URL.Path, "/"), endpoint.suffix) {
				return provider, endpoint.api, nil
			}
		}
	}
	return "", "", &UnguardedRequestError{Reason: fmt.Sprintf("%s %s is not a metered endpoint", request.Method, request.URL.Path)}
}

func (g *guard) handle(request *http.Request, next Next) (*http.Response, error) {
	switch request.Method {
	case http.MethodGet, http.MethodHead, http.MethodDelete, http.MethodOptions, "":
		return next(request) // retrieval and housekeeping: no model runs
	}
	provider, api, err := g.target(request)
	if err != nil {
		if g.options.Unmetered != nil && g.options.Unmetered(request) {
			return next(request)
		}
		if request.Body != nil {
			_ = request.Body.Close()
		}
		return nil, err
	}
	call, _ := request.Context().Value(callKey{}).(Call)
	body, err := readRequest(request, api)
	if err != nil {
		return nil, err
	}
	bound, err := g.bound(call, provider, api, body)
	if err != nil {
		return nil, err
	}
	reservation, err := g.client.reserve(request.Context(), bound, call.ReserveOptions, call.Strict || g.client.config.Strict)
	if err != nil {
		return nil, err
	}
	exchange := &exchange{
		client: g.client, call: call, reservation: reservation, request: request, body: body,
		next: next, profile: profiles[provider], retries: g.options.MaxRetries, api: api, provider: provider,
	}
	if exchange.retries == 0 {
		exchange.retries = defaultMaxRetries
	}
	return exchange.run()
}

func (g *guard) bound(call Call, provider, api string, body []byte) (Bound, error) {
	if call.Bound == nil {
		return RequestBound(provider, api, body)
	}
	bound := *call.Bound
	var named struct{ Model string }
	if err := json.Unmarshal(body, &named); err != nil {
		return Bound{}, &UnguardedRequestError{Reason: "the request body is not a JSON object"}
	}
	if bound.Provider != provider || bound.API != api || bound.Model != named.Model {
		return Bound{}, invalid("the bound is for %s/%s %s, the request is %s/%s %s",
			bound.Provider, bound.API, bound.Model, provider, api, named.Model)
	}
	if bound.Requested == nil {
		bound.Requested = measure.Requested(api, body)
	}
	return bound, nil
}

// readRequest reads the JSON body. Chat streams report usage only on request, so the option is
// added unless the caller set it.
func readRequest(request *http.Request, api string) ([]byte, error) {
	if request.Body == nil {
		return nil, &UnguardedRequestError{Reason: "the request has no body"}
	}
	defer request.Body.Close()
	if encoding := request.Header.Get("Content-Encoding"); encoding != "" && encoding != "identity" {
		return nil, &UnguardedRequestError{Reason: "the request body is compressed"}
	}
	body, err := io.ReadAll(request.Body)
	if err != nil {
		return nil, err
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(body, &fields); err != nil || fields == nil {
		return nil, &UnguardedRequestError{Reason: "the request body is not a JSON object"}
	}
	if api != usage.ChatCompletions || string(fields["stream"]) != "true" {
		return body, nil
	}
	options := map[string]json.RawMessage{}
	if raw := fields["stream_options"]; raw != nil {
		if err := json.Unmarshal(raw, &options); err != nil {
			return nil, &UnguardedRequestError{Reason: "stream_options is not an object"}
		}
	}
	if options == nil {
		options = map[string]json.RawMessage{} // "stream_options": null
	}
	if _, chosen := options["include_usage"]; chosen {
		return body, nil
	}
	options["include_usage"] = json.RawMessage("true")
	if fields["stream_options"], err = marshal(options); err != nil {
		return nil, err
	}
	return marshal(fields)
}

// marshal encodes without HTML escaping, so that untouched fields keep their exact text.
func marshal(value any) ([]byte, error) {
	var buffer bytes.Buffer
	encoder := json.NewEncoder(&buffer)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(buffer.Bytes(), []byte("\n")), nil
}

// exchange is one guarded logical call.
type exchange struct {
	client        *Client
	call          Call
	reservation   *Reservation
	request       *http.Request
	body          []byte
	next          Next
	profile       RetryProfile
	retries       int
	provider, api string
}

func (e *exchange) run() (*http.Response, error) {
	settling := false // the reservation now belongs to the response body
	defer func() {
		if !settling {
			e.report(e.reservation.Close())
		}
	}()
	for taken := 0; ; taken++ {
		attempt, err := e.reservation.Begin(e.request.Context())
		if err != nil {
			return nil, err
		}
		response, err := e.next(e.attemptRequest(taken))
		var failure Failure
		switch {
		case err != nil:
			failure = inspect(errors.Join(err, errConnection))
		case response.StatusCode >= 300:
			failure = inspectResponse(response)
		case isEventStream(response):
			e.report(attempt.Succeed())
			settling = true
			response.Body = newStreamBody(response.Body, e, response)
			return response, nil
		default:
			content, readErr := io.ReadAll(response.Body)
			_ = response.Body.Close()
			response.Body = &replayBody{Reader: bytes.NewReader(content), err: readErr}
			if readErr == nil || !e.profile.droppedBody || taken >= e.retries || e.request.Context().Err() != nil {
				e.report(attempt.Succeed())
				settling = true
				e.settle(response, e.readUsage(response, content, readErr))
				return response, nil
			}
			failure = inspect(errors.Join(readErr, errConnection))
			failure.Header, failure.RequestID = response.Header, requestID(response)
		}
		_, spoolErr := attempt.fail(failure)
		e.report(spoolErr)
		if spoolErr != nil || e.request.Context().Err() != nil || taken >= e.retries || !e.profile.shouldRetry(failure) {
			return response, err
		}
		if response != nil {
			_ = response.Body.Close()
		}
		if err := sleep(e.request.Context(), e.profile.delay(taken, failure, rand.Float64())); err != nil {
			return nil, err
		}
	}
}

// attemptRequest returns a request that is sent at most once: without GetBody, net/http neither
// replays it on a new connection nor follows a 307 or 308 redirect with it.
func (e *exchange) attemptRequest(retriesTaken int) *http.Request {
	request := e.request.Clone(e.request.Context())
	request.Body = io.NopCloser(bytes.NewReader(e.body))
	request.GetBody = nil
	request.ContentLength = int64(len(e.body))
	if request.Header.Get("Content-Length") != "" {
		request.Header.Set("Content-Length", strconv.Itoa(len(e.body)))
	}
	if request.Header.Get("X-Stainless-Retry-Count") != "" {
		request.Header.Set("X-Stainless-Retry-Count", strconv.Itoa(retriesTaken))
	}
	return request
}

// readUsage reports what the provider said about the usage. An answer without readable usage is
// reported too: the server records its cost as uncertain.
func (e *exchange) readUsage(response *http.Response, content []byte, readErr error) *usage.Report {
	if readErr != nil {
		return nil // the caller sees the error; the cost stays uncertain
	}
	encoding := contentEncoding(response)
	if encoding != "" {
		content = nil
	}
	report, err := usage.FromResponse(e.provider, e.api, content)
	switch {
	case err != nil:
		e.report(err)
	case encoding != "":
		e.report(fmt.Errorf("usage of reservation %s is unknown: the response is %s-encoded", e.reservation.id, encoding))
	case report.Unreadable() > 0:
		e.report(fmt.Errorf("usage of reservation %s is unknown: the response cannot be read", e.reservation.id))
	}
	return report
}

// contentEncoding returns the encoding of a body that is not plain, or "".
func contentEncoding(response *http.Response) string {
	if encoding := response.Header.Get("Content-Encoding"); encoding != "identity" {
		return encoding
	}
	return ""
}

// settle records the result. The provider was paid and answered, so a spool failure must not
// withhold the answer: it is reported, and the durable intent keeps the cost uncertain.
func (e *exchange) settle(response *http.Response, report *usage.Report) {
	outcome, err := e.reservation.Settle(Settlement{
		Report: report, HTTPStatus: response.StatusCode, RequestID: requestID(response),
	})
	if err != nil {
		e.report(errors.Join(err, e.reservation.Close()))
	}
	if e.call.OnSettled != nil {
		if outcome == "" {
			outcome = Uncertain
		}
		e.call.OnSettled(Settled{ReservationID: e.reservation.id, Outcome: outcome, Report: report})
	}
}

func (e *exchange) report(err error) {
	if err != nil {
		e.client.config.OnError(err)
	}
}

func requestID(response *http.Response) string {
	if id := response.Header.Get("X-Request-Id"); id != "" {
		return id
	}
	return response.Header.Get("Request-Id")
}

func isEventStream(response *http.Response) bool {
	kind, _, _ := mime.ParseMediaType(response.Header.Get("Content-Type"))
	return kind == "text/event-stream"
}

// inspectResponse classifies an error response and leaves its body readable.
func inspectResponse(response *http.Response) Failure {
	failure := Failure{
		Status: response.StatusCode, Header: response.Header, RequestID: requestID(response),
		Type: fmt.Sprintf("http_%d", response.StatusCode),
	}
	content, err := io.ReadAll(io.LimitReader(response.Body, maxErrorBody))
	response.Body = &replayBody{Reader: io.MultiReader(bytes.NewReader(content), response.Body), err: err, closer: response.Body}
	document, decodeErr := canonical.DecodeObject(content)
	if decodeErr != nil {
		return failure
	}
	details, _ := document["error"].(map[string]any)
	for _, name := range []string{"type", "code", "status"} {
		// Anything longer than an identifier could quote the request.
		if text, _ := details[name].(string); wire.IsIdentifier(text) {
			failure.Type = text
			break
		}
	}
	return failure
}

// replayBody serves content that was already read, and then the error that ended it.
type replayBody struct {
	io.Reader
	err    error
	closer io.Closer
}

func (b *replayBody) Read(p []byte) (int, error) {
	n, err := b.Reader.Read(p)
	if errors.Is(err, io.EOF) && b.err != nil {
		err = b.err
	}
	return n, err
}

func (b *replayBody) Close() error {
	if b.closer != nil {
		return b.closer.Close()
	}
	return nil
}
