package usagegate

import (
	"context"
	"errors"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

func chatRequestBound(t testing.TB) Bound {
	t.Helper()
	bound, err := RequestBound(usage.OpenAI, usage.ChatCompletions, []byte(chatRequest))
	if err != nil {
		t.Fatal(err)
	}
	return bound
}

func TestServerDecidesTheBound(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.bound, s.quality = 1234, "partial" })
	client := newClient(t, server, nil)
	r, err := client.Reserve(t.Context(), chatRequestBound(t), ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if bound := r.Bound(); bound.Nano != 1234 || bound.Quality() != pricing.Partial || r.HoldNano() != 1234 {
		t.Errorf("got %+v and a hold of %d", bound, r.HoldNano())
	}
	// The first attempt may be billed, so the second one needs the same amount again.
	calls := 0
	err = r.Run(t.Context(), RetryOptions{Profile: OpenAIRetry, MaxRetries: 1}, func(context.Context, *Attempt) error {
		if calls++; calls == 1 {
			return &ProviderError{Failure: Failure{Status: 500, Header: http.Header{"Retry-After-Ms": {"1"}}}}
		}
		return nil
	})
	if err != nil || server.held(r.ID()) != 2*1234 {
		t.Errorf("held %d after a retry (%v)", server.held(r.ID()), err)
	}
	if err := r.Close(); err != nil {
		t.Error(err)
	}

	server.set(func(s *meterServer) { s.deny = true })
	_, err = client.Reserve(t.Context(), chatRequestBound(t), ReserveOptions{})
	var exceeded *BudgetExceededError
	if !errors.As(err, &exceeded) || exceeded.RequestedNano != 1234 {
		t.Errorf("denial: got %v", err)
	}
}

func TestStrictCallsNeedAVerifiedBound(t *testing.T) {
	for name, item := range map[string]struct {
		config, call bool
		quality      string
		refused      bool
	}{
		"client":          {true, false, "provisional", true},
		"call":            {false, true, "partial", true},
		"verified":        {true, true, "verified", false},
		"budget, not SDK": {false, false, "", true},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			server.set(func(s *meterServer) { s.quality, s.unbounded = item.quality, item.quality == "" })
			client := newClient(t, server, func(c *Config) { c.Strict = item.config })
			calls := 0
			provider, address := guarded(t, client, GuardOptions{}, func(w http.ResponseWriter, _ *http.Request) {
				calls++
				respondJSON(w, 200, chatResponse)
			})
			ctx := WithCall(t.Context(), Call{Strict: item.call})
			_, _, err := postCall(t, ctx, provider, address+"/v1/chat/completions", chatRequest)
			if strict := server.admission(0)["require_verified"] == true; strict != (item.config || item.call) {
				t.Errorf("admission: got %v", server.admission(0))
			}
			flush(t, client)
			if !item.refused {
				if err != nil || calls != 1 {
					t.Errorf("got %v after %d calls", err, calls)
				}
				return
			}
			var unbounded *pricing.UnboundedError
			var rejected *AdmissionRejectedError
			if !errors.As(err, &unbounded) || unbounded.Reasons[0] != "prices are not verified" || calls != 0 {
				t.Errorf("got %v after %d calls", err, calls)
			}
			if !errors.As(err, &rejected) || rejected.Status != 422 || rejected.Code != "unbounded_request" {
				t.Errorf("the refusal of the server is lost: %v", err)
			}
			expectKinds(t, server, "reservation_abandoned")
		})
	}
	t.Run("manual bound", func(t *testing.T) {
		server := newMeterServer(t)
		client := newClient(t, server, func(c *Config) { c.Strict = true })
		var unbounded *pricing.UnboundedError
		if _, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{}); !errors.As(err, &unbounded) || len(server.called()) != 0 {
			t.Errorf("got %v after %v", err, server.called())
		}
	})
}

func TestOlderServersAreRefusedBeforeDispatch(t *testing.T) {
	manual := chatBound(1000)
	for name, item := range map[string]struct {
		contracts string
		ignores   bool
		status    int
		bound     *Bound
		missing   string
	}{
		"refuses measurements":  {"", false, 0, nil, "measurement"},
		"ignores measurements":  {"", true, 0, nil, "measurement"},
		"has no such endpoint":  {"", false, 404, nil, "measurement"},
		"reads no measurements": {"report=1", false, 422, nil, "measurement"},
		"reads no reports":      {"measurement=1", false, 0, nil, "report"},
		"manual bound":          {"", false, 0, &manual, "report"},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			server.set(func(s *meterServer) { s.contracts, s.ignores, s.status = item.contracts, item.ignores, item.status })
			client := newClient(t, server, nil)
			provider, address := guarded(t, client, GuardOptions{}, func(http.ResponseWriter, *http.Request) { t.Error("dispatched") })
			_, _, err := postCall(t, WithCall(t.Context(), Call{Bound: item.bound}), provider, address+"/v1/chat/completions", chatRequest)
			var incompatible *IncompatibleServerError
			if !errors.As(err, &incompatible) || incompatible.Contract != item.missing || !strings.Contains(err.Error(), "Upgrade the server") {
				t.Errorf("got %v", err)
			}
			flush(t, client)
			expectKinds(t, server, "reservation_abandoned")
		})
	}
}

func TestQuoteAsksTheServer(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.bound, s.failures = 1234, 1 })
	client := newClient(t, server, nil)
	quote, err := client.Quote(usage.OpenAI, usage.ChatCompletions, []byte(chatRequest))
	if err != nil {
		t.Fatal(err)
	}
	if quote.HoldNano != 1234 || quote.Quality != pricing.Provisional || quote.Reasons[0] != "because" || quote.Model != "resolved" ||
		quote.ModelRequested != "gpt-4o-mini" || quote.InputTokens != 12 || quote.OutputTokens != 5 {
		t.Errorf("got %+v", quote)
	}
	if calls := server.called(); len(calls) != 2 || calls[1] != "/v1/quotes" || server.quotes[0]["measurement"] == nil {
		t.Errorf("calls %v, body %v", calls, server.quotes)
	}
	// The prices may change until the call is admitted, so admission computes the bound again.
	server.set(func(s *meterServer) { s.bound = 2000 })
	r, err := client.Reserve(t.Context(), BoundFromQuote(quote), ReserveOptions{})
	if err != nil || r.Bound().Nano != 2000 || server.admission(0)["measurements"] == nil {
		t.Errorf("got %v (%v)", server.admission(0), err)
	}
	flush(t, client)
	expectKinds(t, server) // a quote reserves nothing and leaves no fact
}

func TestQuoteErrors(t *testing.T) {
	var unbounded *pricing.UnboundedError
	var incompatible *IncompatibleServerError
	var unavailable *EnforcementUnavailableError
	for name, item := range map[string]struct {
		change func(*meterServer)
		target any
	}{
		"unbounded":       {func(s *meterServer) { s.unbounded = true }, &unbounded},
		"not verified":    {func(*meterServer) {}, &unbounded},
		"older server":    {func(s *meterServer) { s.contracts, s.status = "", 404 }, &incompatible},
		"ignored":         {func(s *meterServer) { s.ignores = true }, &incompatible},
		"does not decide": {func(s *meterServer) { s.status = 503 }, &unavailable},
	} {
		server := newMeterServer(t)
		server.set(item.change)
		client := newClient(t, server, func(c *Config) { c.Strict, c.AdmissionTimeout = true, 100*time.Millisecond })
		if quote, err := client.Quote(usage.OpenAI, usage.ChatCompletions, []byte(chatRequest)); !errors.As(err, item.target) {
			t.Errorf("%s: got %+v (%v)", name, quote, err)
		}
	}
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	if _, err := client.Quote(usage.OpenAI, usage.ChatCompletions, []byte(`{"messages":[]}`)); !errors.As(err, &unbounded) || len(server.called()) != 0 {
		t.Errorf("unmeasurable request: got %v after %v", err, server.called())
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := client.QuoteContext(ctx, usage.OpenAI, usage.ChatCompletions, []byte(chatRequest)); !errors.Is(err, context.Canceled) {
		t.Errorf("cancelled: got %v", err)
	}
}

func TestProviderWithACompatibleAPIIsMeasured(t *testing.T) {
	bound, err := RequestBound("groq", usage.ChatCompletions, []byte(chatRequest))
	if err != nil || bound.Provider != "groq" || bound.measurement.Protocol != usage.OpenAI {
		t.Errorf("got %+v (%v)", bound, err)
	}
}

// TestContentStaysInTheProcess sends secrets in every part of requests and answers.
func TestContentStaysInTheProcess(t *testing.T) {
	const secret = "SECRET"
	chat := `{"model":"m","max_tokens":5,"user":"SECRET","metadata":{"SECRET":"SECRET"},"messages":[
		{"role":"system","content":"SECRET"},{"role":"user","content":[{"type":"text","text":"SECRET"},{"type":"image_url","image_url":{"url":"SECRET"}}]},
		{"role":"assistant","tool_calls":[{"function":{"name":"SECRET","arguments":"{\"SECRET\":1}"}}]}],
		"tools":[{"type":"function","function":{"name":"SECRET","description":"SECRET","parameters":{"SECRET":{}}}}],
		"response_format":{"SECRET":"SECRET"},"prompt_cache_options":{"ttl":"SECRET"},"stop":["SECRET"]`
	answer := `{"id":"SECRET","model":"m","status":"SECRET status","service_tier":"SECRET tier","SECRET":1,
		"choices":[{"finish_reason":"SECRET","message":{"content":"SECRET"}}],"output":[{"type":"SECRET kind","text":"SECRET"}],
		"content":[{"type":"text","text":"SECRET"}],
		"usage":{"prompt_tokens":3,"SECRET counter":4,"note":"SECRET","speed":"SECRET speed","nested":{"type":"SECRET type","list":["SECRET"]}}}`
	messages := `{"model":"m","max_tokens":5,"system":"SECRET","messages":[{"role":"user","content":[{"type":"tool_use","name":"SECRET","input":{"SECRET":"SECRET"}}]}],
		"tools":[{"type":"SECRET","name":"SECRET"}],"mcp_servers":[{"url":"SECRET","authorization_token":"SECRET"}],"compaction":{"instructions":"SECRET"}}`
	stream := sse(`{"model":"m","choices":[{"delta":{"content":"SECRET"}}]}`, `SECRET {`, `{"error":{"message":"SECRET"}}`,
		`{"choices":[],"usage":{"prompt_tokens":3,"SECRET counter":4,"note":"SECRET"}}`)
	for name, item := range map[string]struct {
		options             GuardOptions
		path, request, body string
		status              int
	}{
		"chat":       {GuardOptions{}, "/v1/chat/completions", chat + "}", answer, 200},
		"stream":     {GuardOptions{}, "/v1/chat/completions", chat + `,"stream":true}`, stream, 200},
		"responses":  {GuardOptions{}, "/v1/responses", `{"model":"m","input":"SECRET","instructions":"SECRET","text":{"SECRET":1},"tools":[{"type":"SECRET"}]}`, answer, 200},
		"embeddings": {GuardOptions{}, "/v1/embeddings", `{"model":"m","input":["SECRET"]}`, answer, 200},
		"messages":   {anthropicHost(), "/v1/messages", messages, answer, 200},
		"not JSON":   {GuardOptions{}, "/v1/chat/completions", chat + "}", "SECRET", 200},
		"refused":    {GuardOptions{}, "/v1/chat/completions", chat + "}", `{"error":{"type":"bad","message":"SECRET","param":"SECRET"}}`, 400},
		"bad tier":   {GuardOptions{}, "/v1/chat/completions", chat + `,"service_tier":"SECRET tier"}`, answer, 200},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			server.set(func(s *meterServer) { s.down = true })
			dir := t.TempDir()
			var mu sync.Mutex
			var logged []string
			log := func(err error) {
				mu.Lock()
				defer mu.Unlock()
				logged = append(logged, err.Error())
			}
			client := newClient(t, server, func(c *Config) { c.SpoolDir, c.OnError = dir, log })
			provider, address := guarded(t, client, item.options, func(w http.ResponseWriter, r *http.Request) {
				if body, _ := io.ReadAll(r.Body); !strings.Contains(string(body), secret) {
					t.Error("the provider did not get the request")
				}
				if strings.HasPrefix(item.body, "data:") {
					w.Header().Set("Content-Type", "text/event-stream")
				}
				w.WriteHeader(item.status)
				_, _ = io.WriteString(w, item.body)
			})
			request, _ := http.NewRequest(http.MethodPost, address+item.path+"?key=SECRET", strings.NewReader(item.request))
			request.Header.Set("Authorization", "Bearer SECRET")
			response, err := provider.Do(request)
			if name == "bad tier" {
				if err == nil || strings.Contains(err.Error(), secret+" tier") {
					t.Errorf("got %v", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if text, err := io.ReadAll(response.Body); err != nil || string(text) != item.body {
				t.Errorf("the caller got %q (%v)", text, err)
			}
			_ = response.Body.Close()
			files := 0
			err = filepath.WalkDir(dir, func(path string, entry fs.DirEntry, err error) error {
				if err != nil || entry.IsDir() {
					return err
				}
				files++
				content, err := os.ReadFile(path)
				if strings.Contains(string(content), secret) {
					t.Errorf("%s has content of the call", path)
				}
				return err
			})
			if err != nil || files == 0 {
				t.Fatalf("%d spool files (%v)", files, err)
			}
			server.set(func(s *meterServer) { s.down = false })
			flush(t, client)
			if received := server.received(); strings.Contains(received, secret) || !strings.Contains(received, "attempt_finished") {
				t.Errorf("the server received %s", received)
			}
			mu.Lock()
			defer mu.Unlock()
			if text := strings.Join(logged, "\n"); strings.Contains(text, secret) {
				t.Errorf("logged %s", text)
			}
		})
	}
}
