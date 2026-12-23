package usagegate

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

const (
	chatRequest       = `{"model":"gpt-4o-mini","max_completion_tokens":5,"messages":[{"role":"user","content":"a<b"}]}`
	chatStreamRequest = `{"model":"gpt-4o-mini","stream":true,"max_completion_tokens":5,"messages":[{"role":"user","content":"a<b"}]}`
	chatResponse      = `{"id":"c","model":"gpt-4o-mini-2024-07-18","service_tier":"default","choices":[{"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14,"prompt_tokens_details":{"cached_tokens":3},"completion_tokens_details":{"reasoning_tokens":1}}}`
	messagesRequest   = `{"model":"claude-3-5-haiku-latest","max_tokens":5,"messages":[{"role":"user","content":"hi"}]}`
	messagesResponse  = `{"id":"m","type":"message","model":"claude-3-5-haiku-20241022","stop_reason":"end_turn","usage":{"input_tokens":20,"cache_read_input_tokens":10,"cache_creation_input_tokens":0,"output_tokens":7,"service_tier":"standard"}}`
)

// guarded starts a provider and returns an http.Client that calls it through the guard.
func guarded(t *testing.T, client *Client, options GuardOptions, provider http.HandlerFunc) (*http.Client, string) {
	t.Helper()
	server := httptest.NewServer(provider)
	t.Cleanup(server.Close)
	address, _ := url.Parse(server.URL)
	if options.Hosts == nil {
		options.Hosts = map[string]string{address.Host: usage.OpenAI}
	} else {
		options.Hosts[address.Host] = options.Hosts[""]
	}
	return &http.Client{Transport: client.Transport(nil, options)}, server.URL
}

func anthropicHost() GuardOptions { return GuardOptions{Hosts: map[string]string{"": usage.Anthropic}} }

func respondJSON(w http.ResponseWriter, status int, body string) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("X-Request-Id", "req_42")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func post(t *testing.T, client *http.Client, address, body string) (*http.Response, string, error) {
	t.Helper()
	return postCall(t, t.Context(), client, address, body)
}

func postCall(t *testing.T, ctx context.Context, client *http.Client, address, body string) (*http.Response, string, error) {
	t.Helper()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, address, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	response, err := client.Do(request)
	if err != nil {
		return nil, "", err
	}
	defer response.Body.Close()
	content, err := io.ReadAll(response.Body)
	return response, string(content), err
}

func TestGuardMetersEveryAPI(t *testing.T) {
	for name, item := range map[string]struct {
		options                 GuardOptions
		path, request, response string
		counters                map[string]int64
	}{
		"chat": {GuardOptions{}, "/v1/chat/completions", chatRequest, chatResponse,
			map[string]int64{"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}},
		"responses": {GuardOptions{}, "/v1/responses", `{"model":"gpt-4o-mini","max_output_tokens":5,"input":"hi"}`,
			`{"id":"r","status":"completed","model":"gpt-4o-mini","service_tier":"default","output":[],"usage":{"input_tokens":9,"input_tokens_details":{"cached_tokens":2},"output_tokens":4,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":13}}`,
			map[string]int64{"input_tokens": 9, "output_tokens": 4, "total_tokens": 13}},
		"embeddings": {GuardOptions{}, "/v1/embeddings", `{"model":"text-embedding-3-small","input":"hello"}`,
			`{"object":"list","model":"text-embedding-3-small","data":[],"usage":{"prompt_tokens":2,"total_tokens":2}}`,
			map[string]int64{"prompt_tokens": 2, "total_tokens": 2}},
		"messages": {anthropicHost(), "/v1/messages", messagesRequest, messagesResponse,
			map[string]int64{"input_tokens": 20, "cache_read_input_tokens": 10, "output_tokens": 7}},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			client := newClient(t, server, nil)
			var sent string
			intents := -1
			provider, address := guarded(t, client, item.options, func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = string(body)
				flush(t, client)
				intents = len(server.of("attempt_intent"))
				respondJSON(w, 200, item.response)
			})
			var settled Settled
			ctx := WithCall(t.Context(), Call{
				ReserveOptions: ReserveOptions{Tags: map[string]string{"team": "a"}},
				OnSettled:      func(s Settled) { settled = s },
			})
			_, body, err := postCall(t, ctx, provider, address+item.path, item.request)
			if err != nil || body != item.response || sent != item.request {
				t.Fatalf("response %q, request %q (%v)", body, sent, err)
			}
			if intents != 1 {
				t.Errorf("the provider was called after %d durable intents", intents)
			}
			if settled.Outcome != Reported {
				t.Fatalf("settled %+v", settled)
			}
			for name, want := range item.counters {
				if got := settled.Report.Counters()[name]; got != want {
					t.Errorf("%s: got %v", name, got)
				}
			}
			flush(t, client)
			expectKinds(t, server, "attempt_intent", "attempt_finished", "reservation_settled")
			finished := server.of("attempt_finished")[0]
			if finished["provider_request_id"] != "req_42" || finished["outcome"] != "reported" || number(finished["v"]) != 2 || finished["usage"] != nil {
				t.Errorf("finished: got %v", finished)
			}
			report := finished["report"].(map[string]any)
			if report["sdk"] != "usagegate-go 0.1.0" || report["model_requested"] == nil || report["stream"] != nil || report["usage"] == nil {
				t.Errorf("report: got %v", report)
			}
			// One request admitted the call, with sizes instead of an amount.
			admission := server.admission(0)
			if len(server.called()) != 1 || admission["bound_nano"] != nil || admission["measurements"] == nil || admission["require_verified"] != nil {
				t.Errorf("admission: got %v", admission)
			}
		})
	}
}

func TestGuardOwnsRetries(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	var counts, bodies []string
	provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		counts, bodies = append(counts, r.Header.Get("X-Stainless-Retry-Count")), append(bodies, string(body))
		if len(bodies) < 3 {
			w.Header().Set("Retry-After-Ms", "1")
			respondJSON(w, 429, `{"error":{"type":"rate_limit_exceeded","message":"secret prompt text"}}`)
			return
		}
		respondJSON(w, 200, chatResponse)
	})
	request, _ := http.NewRequest(http.MethodPost, address+"/v1/chat/completions", strings.NewReader(chatRequest))
	request.Header.Set("X-Stainless-Retry-Count", "0")
	response, err := provider.Do(request)
	if err != nil || response.StatusCode != 200 {
		t.Fatal(response, err)
	}
	if strings.Join(counts, ",") != "0,1,2" || bodies[0] != chatRequest || bodies[2] != chatRequest {
		t.Errorf("counts %v, bodies %q", counts, bodies)
	}
	flush(t, client)
	finished := server.of("attempt_finished")
	if len(server.of("attempt_intent")) != 3 || len(finished) != 3 || finished[0]["error_class"] != "rate_limit_exceeded" ||
		finished[0]["outcome"] != "uncertain" || finished[2]["outcome"] != "reported" {
		t.Errorf("finished: got %v", finished)
	}
	if text := fmt.Sprint(server.of("")); strings.Contains(text, "secret") || strings.Contains(text, "a<b") {
		t.Error("a fact contains message content")
	}
}

func TestGuardReturnsTheLastErrorUnchanged(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	calls := 0
	provider, address := guarded(t, client, GuardOptions{MaxRetries: -1}, func(w http.ResponseWriter, _ *http.Request) {
		calls++
		respondJSON(w, 500, `{"error":{"message":"boom"}}`)
	})
	response, body, err := post(t, provider, address+"/v1/chat/completions", chatRequest)
	if err != nil || response.StatusCode != 500 || body != `{"error":{"message":"boom"}}` || calls != 1 {
		t.Errorf("got %v %q (%v) after %d calls", response, body, err, calls)
	}
}

func TestGuardDoesNotFollowRedirectsWithTheBody(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	var calls atomic.Int32
	provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		http.Redirect(w, r, "/v1/chat/completions", http.StatusTemporaryRedirect)
	})
	request, _ := http.NewRequest(http.MethodPost, address+"/v1/chat/completions", io.NopCloser(strings.NewReader(chatRequest)))
	response, err := provider.Do(request)
	if err != nil || response.StatusCode != http.StatusTemporaryRedirect || calls.Load() != 1 {
		t.Errorf("got %v (%v) after %d calls", response, err, calls.Load())
	}
	flush(t, client)
	expectKinds(t, server, "attempt_intent", "attempt_finished", "reservation_settled")
}

func TestUnreachableProviderIsNotDispatched(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	closed := httptest.NewServer(nil)
	closed.Close()
	target, _ := url.Parse(closed.URL)
	provider := &http.Client{Transport: client.Transport(nil, GuardOptions{Hosts: map[string]string{target.Host: usage.OpenAI}, MaxRetries: 1})}
	if _, _, err := post(t, provider, closed.URL+"/v1/chat/completions", chatRequest); err == nil {
		t.Fatal("expected an error")
	}
	flush(t, client)
	finished := server.of("attempt_finished")
	if len(finished) != 2 || finished[0]["outcome"] != "not_dispatched" || finished[1]["outcome"] != "not_dispatched" {
		t.Errorf("got %v", finished)
	}
	if len(server.called()) != 1 {
		t.Errorf("an unsent attempt was topped up: %v", server.called())
	}
}

func TestDeniedCallsNeverReachTheProvider(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.deny = true })
	client := newClient(t, server, nil)
	provider, address := guarded(t, client, GuardOptions{}, func(http.ResponseWriter, *http.Request) { t.Error("dispatched") })
	_, _, err := post(t, provider, address+"/v1/chat/completions", chatRequest)
	var exceeded *BudgetExceededError
	if !errors.As(err, &exceeded) {
		t.Errorf("got %v", err)
	}
}

func TestGuardRefusesWhatItCannotMeter(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	var calls atomic.Int32
	answer := func(w http.ResponseWriter, _ *http.Request) { calls.Add(1); respondJSON(w, 200, "{}") }
	provider, address := guarded(t, client, GuardOptions{
		Unmetered: func(r *http.Request) bool { return strings.HasSuffix(r.URL.Path, "/files") },
	}, answer)
	var unguarded *UnguardedRequestError
	var unbounded *pricing.UnboundedError
	for name, item := range map[string]struct {
		path, body string
		target     any
	}{
		"batches":  {"/v1/batches", `{}`, &unguarded},
		"not JSON": {"/v1/chat/completions", `hello`, &unguarded},
		"no model": {"/v1/chat/completions", `{"messages":[]}`, &unbounded},
	} {
		if _, _, err := post(t, provider, address+item.path, item.body); !errors.As(err, item.target) {
			t.Errorf("%s: got %v", name, err)
		}
	}
	other := httptest.NewServer(http.HandlerFunc(answer))
	defer other.Close()
	if _, _, err := post(t, provider, other.URL+"/v1/chat/completions", chatRequest); !errors.As(err, &unguarded) {
		t.Errorf("unknown host: got %v", err)
	}
	if calls.Load() != 0 || len(server.called()) != 0 {
		t.Errorf("%d refused requests were sent, admissions %v", calls.Load(), server.called())
	}
	if _, _, err := post(t, provider, address+"/v1/files", "raw"); err != nil || calls.Load() != 1 {
		t.Errorf("unmetered request: got %v", err)
	}
	if response, err := provider.Get(address + "/v1/models"); err != nil || response.StatusCode != 200 {
		t.Errorf("GET: got %v (%v)", response, err)
	}
}

func TestExplicitBoundCoversUnboundableRequests(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, _ *http.Request) { respondJSON(w, 200, chatResponse) })
	bound := chatBound(777)
	image := `{"model":"gpt-4o-mini","service_tier":"flex","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"x"}}]}]}`
	if _, _, err := postCall(t, WithCall(t.Context(), Call{Bound: &bound}), provider, address+"/v1/chat/completions", image); err != nil {
		t.Fatal(err)
	}
	flush(t, client)
	reported := server.of("attempt_finished")[0]["report"].(map[string]any)
	if requested := fmt.Sprint(reported["requested"]); requested != "map[service_tier:flex]" {
		t.Errorf("requested attributes: got %s", requested)
	}
	if admission := server.admission(0); number(admission["bound_nano"]) != 777 || admission["bound_quality"] != "provisional" || admission["measurements"] != nil {
		t.Errorf("got %v", admission)
	}
	bound.Model = "gpt-4o"
	if _, _, err := postCall(t, WithCall(t.Context(), Call{Bound: &bound}), provider, address+"/v1/chat/completions", chatRequest); !errors.Is(err, ErrInvalid) {
		t.Errorf("bound for another model: got %v", err)
	}
	bound.Model = "gpt-4o-mini"
	var unbounded *pricing.UnboundedError
	if _, _, err := postCall(t, WithCall(t.Context(), Call{Bound: &bound, Strict: true}), provider, address+"/v1/chat/completions", chatRequest); !errors.As(err, &unbounded) {
		t.Errorf("strict: got %v", err)
	}
}

func TestResponseCutOffAfterSuccess(t *testing.T) {
	cut := func(calls *atomic.Int32, complete string) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) {
			if calls.Add(1) > 1 {
				respondJSON(w, 200, complete)
				return
			}
			w.Header().Set("Content-Length", "1000")
			respondJSON(w, 200, `{"id":`)
		}
	}
	t.Run("openai returns the error", func(t *testing.T) {
		server := newMeterServer(t)
		client := newClient(t, server, nil)
		var calls atomic.Int32
		provider, address := guarded(t, client, GuardOptions{}, cut(&calls, chatResponse))
		_, body, err := post(t, provider, address+"/v1/chat/completions", chatRequest)
		if !errors.Is(err, io.ErrUnexpectedEOF) || body != `{"id":` || calls.Load() != 1 {
			t.Errorf("got %q (%v) after %d calls", body, err, calls.Load())
		}
		flush(t, client)
		if got := server.of("attempt_finished"); len(got) != 1 || got[0]["outcome"] != "uncertain" || got[0]["report"] != nil || number(got[0]["v"]) != 1 {
			t.Errorf("got %v", got)
		}
	})
	t.Run("anthropic retries", func(t *testing.T) {
		server := newMeterServer(t)
		client := newClient(t, server, nil)
		var calls atomic.Int32
		provider, address := guarded(t, client, anthropicHost(), cut(&calls, messagesResponse))
		_, body, err := post(t, provider, address+"/v1/messages", messagesRequest)
		if err != nil || body != messagesResponse || calls.Load() != 2 {
			t.Errorf("got %q (%v) after %d calls", body, err, calls.Load())
		}
		flush(t, client)
		if got := server.of("attempt_finished"); len(got) != 2 || got[0]["outcome"] != "uncertain" || got[1]["outcome"] != "reported" {
			t.Errorf("got %v", got)
		}
	})
}

func TestCancelledCallIsUncertain(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	arrived := make(chan struct{})
	provider, address := guarded(t, client, GuardOptions{}, func(_ http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		close(arrived)
		<-r.Context().Done()
	})
	ctx, cancel := context.WithCancel(t.Context())
	go func() { <-arrived; cancel() }()
	if _, _, err := postCall(t, ctx, provider, address+"/v1/chat/completions", chatRequest); !errors.Is(err, context.Canceled) {
		t.Errorf("got %v", err)
	}
	flush(t, client)
	expectKinds(t, server, "attempt_intent", "attempt_finished", "reservation_settled")
	if got := server.of("attempt_finished")[0]; got["outcome"] != "uncertain" {
		t.Errorf("got %v", got)
	}
}

// ------------------------------------------------------------------ streams

func sse(events ...string) string { return "data: " + strings.Join(events, "\n\ndata: ") + "\n\n" }

var (
	chatChunks = []string{
		`{"model":"gpt-4o-mini","service_tier":"default","choices":[{"delta":{"content":"hi"},"finish_reason":null}],"usage":null}`,
		`{"model":"gpt-4o-mini","service_tier":"default","choices":[{"delta":{},"finish_reason":"stop"}],"usage":null}`,
		`{"model":"gpt-4o-mini","service_tier":"default","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`,
	}
	messageEvents = []string{
		`{"type":"message_start","message":{"model":"claude-3-5-haiku-20241022","usage":{"input_tokens":20,"cache_read_input_tokens":10,"cache_creation_input_tokens":0,"output_tokens":1,"service_tier":"standard"}}}`,
		`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}`,
		`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}`,
		`{"type":"message_stop"}`,
	}
)

// observed names what a report says about its stream.
func observed(report map[string]any) string {
	var seen []string
	for _, name := range []string{"interrupted", "errored", "ended", "totals"} {
		if report["stream"].(map[string]any)[name] == true {
			seen = append(seen, name)
		}
	}
	if report["usage"] != nil {
		seen = append(seen, "usage")
	}
	return strings.Join(seen, " ")
}

func TestStreams(t *testing.T) {
	chat, messages := sse(append(chatChunks, "[DONE]")...), sse(messageEvents...)
	failure := `{"type":"error","error":{"type":"overloaded_error","message":"x"}}`
	for name, item := range map[string]struct {
		options       GuardOptions
		path, request string
		stream        string
		cut           bool // the connection breaks after the stream text
		readUntil     int  // the caller closes the body after this many bytes
		want          string
	}{
		"chat":                    {GuardOptions{}, "/v1/chat/completions", chatStreamRequest, chat, false, 0, "ended totals usage"},
		"chat closed at the end":  {GuardOptions{}, "/v1/chat/completions", chatStreamRequest, chat, false, len(chat), "ended totals usage"},
		"chat without usage":      {GuardOptions{}, "/v1/chat/completions", chatStreamRequest, sse(chatChunks[:2]...), false, 0, "ended"},
		"chat cut":                {GuardOptions{}, "/v1/chat/completions", chatStreamRequest, sse(chatChunks[:1]...), true, 0, "interrupted"},
		"chat closed early":       {GuardOptions{}, "/v1/chat/completions", chatStreamRequest, chat, false, 20, "interrupted"},
		"chat with an error":      {GuardOptions{}, "/v1/chat/completions", chatStreamRequest, sse(chatChunks[0], failure), false, 0, "errored"},
		"messages":                {anthropicHost(), "/v1/messages", messagesRequest, messages, false, 0, "ended totals usage"},
		"messages with CRLF":      {anthropicHost(), "/v1/messages", messagesRequest, strings.ReplaceAll(messages, "\n", "\r\n"), false, 0, "ended totals usage"},
		"messages cut":            {anthropicHost(), "/v1/messages", messagesRequest, sse(messageEvents[:2]...), true, 0, "interrupted usage"},
		"messages without a stop": {anthropicHost(), "/v1/messages", messagesRequest, sse(messageEvents[:3]...), false, 0, "totals usage"},
		"messages closed early":   {anthropicHost(), "/v1/messages", messagesRequest, messages, false, len(sse(messageEvents[0])), "interrupted usage"},
		"messages with an error":  {anthropicHost(), "/v1/messages", messagesRequest, sse(messageEvents[0], failure), false, 0, "errored usage"},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			client := newClient(t, server, nil)
			provider, address := guarded(t, client, item.options, func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				if injected := bytes.Contains(body, []byte(`"stream_options":{"include_usage":true}`)); injected != strings.Contains(item.path, "chat") {
					t.Errorf("request body: %s", body)
				}
				if !bytes.Contains(body, []byte("a<b")) && strings.Contains(item.path, "chat") {
					t.Errorf("the message text was changed: %s", body)
				}
				w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
				_, _ = io.WriteString(w, item.stream)
				w.(http.Flusher).Flush()
				if item.cut {
					panic(http.ErrAbortHandler)
				}
			})
			settlements := 0
			var settled Settled
			ctx := WithCall(t.Context(), Call{OnSettled: func(s Settled) { settled = s; settlements++ }})
			request, _ := http.NewRequestWithContext(ctx, http.MethodPost, address+item.path, strings.NewReader(item.request))
			response, err := provider.Do(request)
			if err != nil {
				t.Fatal(err)
			}
			var text []byte
			if item.readUntil > 0 {
				text = make([]byte, item.readUntil)
				_, err = io.ReadFull(response.Body, text)
			} else {
				text, err = io.ReadAll(response.Body)
			}
			if (err != nil) != item.cut || !strings.HasPrefix(item.stream, string(text)) || len(text) == 0 {
				t.Errorf("read %d bytes (%v)", len(text), err)
			}
			_ = response.Body.Close()
			_ = response.Body.Close()
			if settlements != 1 || settled.Outcome != Reported || settled.Report == nil {
				t.Errorf("settled %d times: %+v", settlements, settled)
			}
			flush(t, client)
			expectKinds(t, server, "attempt_intent", "attempt_finished", "reservation_settled")
			finished := server.of("attempt_finished")[0]
			seen := observed(finished["report"].(map[string]any))
			if item.readUntil == len(item.stream) {
				// The transport may return the end of the body with its last bytes, or later. The
				// events have ended either way.
				seen = strings.TrimPrefix(seen, "interrupted ")
			}
			if finished["outcome"] != "reported" || seen != item.want {
				t.Errorf("finished: got %v, want %s", finished, item.want)
			}
		})
	}
}

func TestStreamIsNotBuffered(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	proceed := make(chan struct{})
	provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, sse(chatChunks[0]))
		w.(http.Flusher).Flush()
		<-proceed
		_, _ = io.WriteString(w, sse(chatChunks[1:]...))
	})
	response, err := provider.Post(address+"/v1/chat/completions", "application/json", strings.NewReader(chatStreamRequest))
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	first := make([]byte, len(sse(chatChunks[0])))
	if _, err := io.ReadFull(response.Body, first); err != nil || string(first) != sse(chatChunks[0]) {
		t.Fatalf("got %q (%v)", first, err)
	}
	close(proceed) // reached only because the first event arrived while the stream was open
	if _, err := io.ReadAll(response.Body); err != nil {
		t.Error(err)
	}
}

func TestCancelledStreamIsReportedAsInterrupted(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, sse(chatChunks[0]))
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	})
	ctx, cancel := context.WithCancel(t.Context())
	request, _ := http.NewRequestWithContext(ctx, http.MethodPost, address+"/v1/chat/completions", strings.NewReader(chatStreamRequest))
	response, err := provider.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	time.AfterFunc(50*time.Millisecond, cancel)
	if _, err := io.ReadAll(response.Body); !errors.Is(err, context.Canceled) {
		t.Errorf("got %v", err)
	}
	flush(t, client)
	if got := server.of("attempt_finished"); len(got) != 1 || observed(got[0]["report"].(map[string]any)) != "interrupted" {
		t.Errorf("got %v", got)
	}
}

func TestEncodedAnswersHaveUnknownUsage(t *testing.T) {
	for name, item := range map[string]struct{ kind, request, body string }{
		"response": {"application/json", chatRequest, chatResponse},
		"stream":   {"text/event-stream", chatStreamRequest, sse(chatChunks...)},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			problems := 0
			client := newClient(t, server, func(c *Config) { c.OnError = func(error) { problems++ } })
			provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", item.kind)
				w.Header().Set("Content-Encoding", "br")
				_, _ = io.WriteString(w, item.body)
			})
			if _, body, err := post(t, provider, address+"/v1/chat/completions", item.request); err != nil || body != item.body {
				t.Errorf("got %q (%v)", body, err)
			}
			flush(t, client)
			finished := server.of("attempt_finished")[0]
			report := finished["report"].(map[string]any)
			if finished["outcome"] != "reported" || report["usage"] != nil || number(report["unreadable"]) != 1 || problems != 1 {
				t.Errorf("got %v after %d reported problems", finished, problems)
			}
		})
	}
}

func TestExplicitIncludeUsageIsKept(t *testing.T) {
	for options, want := range map[string]string{
		`{"include_usage":false}`: `{"include_usage":false}`,
		`{"x":1}`:                 `{"include_usage":true,"x":1}`,
		`null`:                    `{"include_usage":true}`,
	} {
		request, _ := http.NewRequest(http.MethodPost, "http://x", strings.NewReader(`{"model":"m","stream":true,"stream_options":`+options+`}`))
		body, err := readRequest(request, usage.ChatCompletions)
		if err != nil || !strings.Contains(string(body), `"stream_options":`+want) {
			t.Errorf("%s: got %s (%v)", options, body, err)
		}
	}
}

func TestEventParserAnySplit(t *testing.T) {
	text := "\uFEFFevent: a\r\ndata: one\r\n\r\n: comment\ndata:two\ndata: lines\n\ndata: [DONE]\r\rdata: last"
	want := "one|two\nlines|last|"
	for size := 1; size <= len(text); size++ {
		var got strings.Builder
		parser := eventParser{event: func(data []byte) { got.Write(data); got.WriteByte('|') }, oversized: func() { t.Error("oversized") }}
		for rest := text; rest != ""; {
			part := rest[:min(size, len(rest))]
			parser.write([]byte(part))
			rest = rest[len(part):]
		}
		parser.end()
		if got.String() != want {
			t.Fatalf("chunks of %d: got %q", size, got.String())
		}
	}
}

func TestEventParserDropsOversizedEvents(t *testing.T) {
	var events []string
	dropped := 0
	parser := eventParser{event: func(data []byte) { events = append(events, string(data)) }, oversized: func() { dropped++ }}
	parser.write([]byte("data: before\n\ndata: "))
	block := bytes.Repeat([]byte("x"), 1<<20)
	for range maxEventBytes>>20 + 2 {
		parser.write(block)
	}
	parser.write([]byte("\ndata: rest\n\ndata: after\n\n"))
	if dropped != 1 || strings.Join(events, ",") != "before,after" {
		t.Errorf("dropped %d, got %v", dropped, events)
	}
}

func TestOnlyIdentifiersAreRecordedAsErrorTypes(t *testing.T) {
	for body, expected := range map[string]string{
		`{"error":{"type":"invalid_request_error","code":"x"}}`:              "invalid_request_error",
		`{"error":{"type":"cannot read 'private text'","code":"bad_input"}}`: "bad_input",
		`{"error":{"type":"cannot read 'private text'"}}`:                    "http_400",
		`{"error":{"type":"` + strings.Repeat("a", 65) + `","code":7}}`:      "http_400",
	} {
		response := &http.Response{StatusCode: 400, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(body))}
		if failure := inspectResponse(response); failure.Type != expected || failure.Status != 400 {
			t.Errorf("%s: %+v", body, failure)
		}
		if content, err := io.ReadAll(response.Body); err != nil || string(content) != body {
			t.Errorf("the caller reads %q, %v", content, err)
		}
	}
}
