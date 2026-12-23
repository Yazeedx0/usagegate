package usagegate

import (
	"context"
	"errors"
	"net"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

func chatBound(nano int64) Bound {
	return ManualBound(nano, usage.OpenAI, usage.ChatCompletions, "gpt-4o-mini")
}

func chatUsage(input, output int64) *usage.Record {
	return &usage.Record{
		Provider: usage.OpenAI, API: usage.ChatCompletions, Model: "gpt-4o-mini", Status: usage.Complete,
		Confirmed: usage.Quantities{"input.text": input, "output.text": output}, Source: "response",
	}
}

func dialError() error { return &net.OpError{Op: "dial", Err: errors.New("connection refused")} }

func chatReport(t testing.TB) *usage.Report {
	t.Helper()
	report, err := usage.FromResponse(usage.OpenAI, usage.ChatCompletions, []byte(chatResponse))
	if err != nil {
		t.Fatal(err)
	}
	return report
}

func succeeded(t testing.TB, client *Client, bound Bound) *Reservation {
	t.Helper()
	r, err := client.Reserve(t.Context(), bound, ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err := r.Run(t.Context(), RetryOptions{}, func(context.Context, *Attempt) error { return nil }); err != nil {
		t.Fatal(err)
	}
	return r
}

func TestReservationSettlesExactUsage(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, func(c *Config) { c.Tags = map[string]string{"service": "search"} })
	r, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{Tags: map[string]string{"team": "a"}, Customer: new("cust-A")})
	if err != nil {
		t.Fatal(err)
	}
	if err := r.Run(t.Context(), RetryOptions{}, func(context.Context, *Attempt) error { return nil }); err != nil {
		t.Fatal(err)
	}
	outcome, err := r.Settle(Settlement{Usage: chatUsage(10, 20), HTTPStatus: 200, RequestID: "req_1"})
	if err != nil || outcome != Exact {
		t.Fatalf("got %s (%v)", outcome, err)
	}
	if _, err := r.Settle(Settlement{}); !errors.Is(err, ErrClosed) {
		t.Errorf("second settlement: got %v", err)
	}
	if err := r.Close(); err != nil {
		t.Error(err)
	}
	flush(t, client)
	expectKinds(t, server, "attempt_intent", "attempt_finished", "reservation_settled")
	settled := server.of("reservation_settled")[0]
	tags := settled["tags"].(map[string]any)
	if tags["service"] != "search" || tags["team"] != "a" || tags["customer"] != "cust-A" {
		t.Errorf("tags: got %v", tags)
	}
	finished := server.of("attempt_finished")[0]
	if finished["outcome"] != "exact" || finished["provider_request_id"] != "req_1" {
		t.Errorf("finished: got %v", finished)
	}
}

func TestDeniedReservationIsAbandoned(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.deny = true })
	client := newClient(t, server, nil)
	_, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	var exceeded *BudgetExceededError
	if !errors.As(err, &exceeded) || exceeded.RequestedNano != 1000 || exceeded.Node == "" {
		t.Fatalf("got %v", err)
	}
	flush(t, client)
	expectKinds(t, server, "reservation_abandoned")
}

func TestServerWithoutDecisionFailsClosed(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.status = http.StatusServiceUnavailable })
	client := newClient(t, server, func(c *Config) { c.AdmissionTimeout = 200 * time.Millisecond })
	_, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	var unavailable *EnforcementUnavailableError
	if !errors.As(err, &unavailable) {
		t.Fatalf("got %v", err)
	}
	if len(server.called()) < 2 {
		t.Errorf("the admission was sent %d times", len(server.called()))
	}
	flush(t, client)
	expectKinds(t, server, "reservation_abandoned") // it may have committed: prove nothing was sent
}

func TestCancelledAdmissionIsAbandoned(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.status = http.StatusServiceUnavailable })
	client := newClient(t, server, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 100*time.Millisecond)
	defer cancel()
	if _, err := client.Reserve(ctx, chatBound(1000), ReserveOptions{}); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("got %v", err)
	}
	flush(t, client)
	expectKinds(t, server, "reservation_abandoned")
}

func TestRetriesHaveTheirOwnIntentsAndHolds(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	r, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	header := http.Header{"Retry-After-Ms": {"1"}}
	calls := 0
	err = r.Run(t.Context(), RetryOptions{Profile: OpenAIRetry, MaxRetries: 3}, func(context.Context, *Attempt) error {
		calls++
		switch calls {
		case 1: // may be billed: the next attempt needs a second hold
			return &ProviderError{Failure: Failure{Status: 500, Header: header, Type: "server_error"}}
		case 2: // never sent: its hold is free for the next attempt
			return dialError()
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := r.Settle(Settlement{Usage: chatUsage(1, 1)}); err != nil {
		t.Fatal(err)
	}
	flush(t, client)
	expectKinds(t, server, "attempt_intent", "attempt_finished", "attempt_intent", "attempt_finished",
		"attempt_intent", "attempt_finished", "reservation_settled")
	var outcomes []string
	for _, item := range server.of("attempt_finished") {
		outcomes = append(outcomes, item["outcome"].(string))
	}
	if !slices.Equal(outcomes, []string{"uncertain", "not_dispatched", "exact"}) {
		t.Errorf("outcomes: got %v", outcomes)
	}
	if server.held(r.ID()) != 2000 || r.HoldNano() != 2000 || len(server.called()) != 2 {
		t.Errorf("hold: got %d after %v", server.held(r.ID()), server.called())
	}
}

func TestTopUpDenialStopsRetries(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	r, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	calls := 0
	err = r.Run(t.Context(), RetryOptions{Profile: AnthropicRetry, MaxRetries: 3}, func(context.Context, *Attempt) error {
		calls++
		server.set(func(s *meterServer) { s.deny = true })
		return &ProviderError{Failure: Failure{Status: 529, Header: http.Header{"Retry-After-Ms": {"1"}}}}
	})
	var exceeded *BudgetExceededError
	if !errors.As(err, &exceeded) || calls != 1 {
		t.Errorf("got %v after %d calls", err, calls)
	}
	if err := r.Close(); err != nil {
		t.Error(err)
	}
	flush(t, client)
	expectKinds(t, server, "attempt_intent", "attempt_finished", "reservation_settled")
}

func TestExpiringReservationIsExtended(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.lease = 20 * time.Second })
	client := newClient(t, server, nil)
	r, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	server.set(func(s *meterServer) { s.lease = 10 * time.Minute })
	if _, err := r.Begin(t.Context()); err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(server.called()[len(server.called())-1], "/extend") || time.Until(*r.deadline) < 9*time.Minute {
		t.Errorf("calls %v, deadline %s", server.called(), r.deadline)
	}
	if err := r.Extend(t.Context(), 1500*time.Millisecond); !errors.Is(err, ErrInvalid) {
		t.Errorf("fractional lease: got %v", err)
	}
}

func TestUnreportedAttemptIsUncertain(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	r, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	attempt, err := r.Begin(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := r.Begin(t.Context()); !errors.Is(err, ErrState) {
		t.Errorf("parallel attempt: got %v", err)
	}
	if err := r.Close(); err != nil {
		t.Fatal(err)
	}
	if err := attempt.Succeed(); !errors.Is(err, ErrClosed) {
		t.Errorf("late report: got %v", err)
	}
	flush(t, client)
	if got := server.of("attempt_finished"); len(got) != 1 || got[0]["outcome"] != "uncertain" {
		t.Errorf("got %v", got)
	}
}

func TestCancelledAttemptStaysUncertain(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	r, err := client.Reserve(t.Context(), chatBound(1000), ReserveOptions{})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	calls := 0
	err = r.Run(ctx, RetryOptions{Profile: OpenAIRetry, MaxRetries: 5}, func(ctx context.Context, _ *Attempt) error {
		calls++
		cancel()
		return ctx.Err()
	})
	if !errors.Is(err, context.Canceled) || calls != 1 {
		t.Errorf("got %v after %d calls", err, calls)
	}
	if err := r.Close(); err != nil {
		t.Fatal(err)
	}
	flush(t, client)
	if got := server.of("attempt_finished"); len(got) != 1 || got[0]["outcome"] != "uncertain" || got[0]["error_class"] != "canceled" {
		t.Errorf("got %v", got)
	}
}

func TestReservationSettlesAReport(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	bound := chatBound(1000)
	bound.Requested = map[string]string{"service_tier": "flex"}
	r := succeeded(t, client, bound)
	if _, err := r.Settle(Settlement{Report: chatReport(t), Usage: chatUsage(1, 1)}); !errors.Is(err, ErrInvalid) {
		t.Errorf("two kinds of evidence: got %v", err)
	}
	if outcome, err := r.Settle(Settlement{Report: chatReport(t), HTTPStatus: 200}); err != nil || outcome != Reported {
		t.Fatalf("got %s (%v)", outcome, err)
	}
	flush(t, client)
	finished := server.of("attempt_finished")[0]
	report := finished["report"].(map[string]any)
	if finished["outcome"] != "reported" || report["model_requested"] != "gpt-4o-mini" || report["requested"].(map[string]any)["service_tier"] != "flex" {
		t.Errorf("got %v", finished)
	}
}

func TestUnusableUsageIsNeverZero(t *testing.T) {
	other := chatUsage(1, 1)
	other.API = usage.Responses
	otherReport, err := usage.FromResponse("groq", usage.ChatCompletions, []byte(chatResponse))
	if err != nil {
		t.Fatal(err)
	}
	for name, item := range map[string]struct {
		evidence Settlement
		want     Outcome
	}{
		"none":                  {Settlement{}, Uncertain},
		"other API":             {Settlement{Usage: other}, Uncertain},
		"report of another one": {Settlement{Report: otherReport}, Uncertain},
		"missing":               {Settlement{Usage: &usage.Record{Provider: usage.OpenAI, API: usage.ChatCompletions, Status: usage.Missing, Unknown: []string{"input.text"}}}, Uncertain},
		"lower bounds":          {Settlement{Usage: &usage.Record{Provider: usage.OpenAI, API: usage.ChatCompletions, Status: usage.Partial, LowerBounds: usage.Quantities{"input.text": 5}, Unknown: []string{"output.text"}}}, LowerBound},
	} {
		t.Run(name, func(t *testing.T) {
			server := newMeterServer(t)
			client := newClient(t, server, nil)
			if outcome, err := succeeded(t, client, chatBound(1000)).Settle(item.evidence); err != nil || outcome != item.want {
				t.Errorf("got %s (%v)", outcome, err)
			}
			flush(t, client)
			if got := server.of("attempt_finished")[0]; got["outcome"] != string(item.want) || got["report"] != nil {
				t.Errorf("got %v", got)
			}
		})
	}
}

func TestInvalidArguments(t *testing.T) {
	server := newMeterServer(t)
	for name, change := range map[string]func(*Config){
		"url": func(c *Config) { c.ServerURL = "usagegate.internal" }, "key": func(c *Config) { c.APIKey = "" },
		"spool": func(c *Config) { c.SpoolDir = "" }, "capacity": func(c *Config) { c.SpoolMaxBytes = 1 },
		"lease": func(c *Config) { c.Lease = 2 * time.Hour }, "tags": func(c *Config) { c.Tags = map[string]string{"team": "*"} },
	} {
		config := Config{ServerURL: server.URL, APIKey: "test-key", SpoolDir: t.TempDir()}
		change(&config)
		if _, err := New(config); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: got %v", name, err)
		}
	}
	client := newClient(t, server, nil)
	unknown, text := chatBound(1), chatBound(1)
	unknown.Requested, text.Requested = map[string]string{"region": "eu"}, map[string]string{"service_tier": "two words"}
	renamed, err := RequestBound(usage.OpenAI, usage.ChatCompletions, []byte(chatRequest))
	if err != nil {
		t.Fatal(err)
	}
	renamed.Model = "gpt-4o"
	for name, bound := range map[string]Bound{
		"zero": chatBound(0), "too large": chatBound(1 << 62), "no model": ManualBound(1, "openai", "responses", ""),
		"unknown attribute": unknown, "attribute with text": text, "measured for another model": renamed,
	} {
		if _, err := client.Reserve(t.Context(), bound, ReserveOptions{}); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: got %v", name, err)
		}
	}
	if _, err := client.Reserve(t.Context(), chatBound(1), ReserveOptions{LogicalCallID: "x"}); !errors.Is(err, ErrInvalid) {
		t.Errorf("logical call id: got %v", err)
	}
	if len(server.called()) != 0 {
		t.Errorf("an invalid call reached the server: %v", server.called())
	}
}

func TestClosedClientRefusesCalls(t *testing.T) {
	server := newMeterServer(t)
	client := newClient(t, server, nil)
	if err := client.Close(t.Context()); err != nil {
		t.Fatal(err)
	}
	var unavailable *SpoolError
	if _, err := client.Reserve(t.Context(), chatBound(1), ReserveOptions{}); !errors.As(err, &unavailable) {
		t.Errorf("got %v", err)
	}
	if err := client.Flush(t.Context()); !errors.Is(err, ErrClosed) {
		t.Errorf("flush: got %v", err)
	}
	if err := client.Close(t.Context()); err != nil {
		t.Errorf("second close: got %v", err)
	}
}
