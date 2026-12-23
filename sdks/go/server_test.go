package usagegate

import (
	"compress/gzip"
	"context"
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/uuid7"
)

// meterServer is a minimal in-memory UsageGate server: it admits everything unless told
// otherwise and records what it receives. The tests in testing/cross_language/go use the real one.
type meterServer struct {
	*httptest.Server
	t testing.TB

	mu         sync.Mutex
	admissions []map[string]any
	quotes     []map[string]any
	calls      []string // paths of all admission calls
	bodies     []string // everything received, unpacked
	holds      map[string]int64
	facts      []map[string]any
	highest    map[string]int64
	deny       bool
	status     int  // answers admission calls with this status if set
	failures   int  // answers this many admission calls with 503 first
	down       bool // refuses facts
	lease      time.Duration

	bound     int64 // of every measured request
	quality   string
	unbounded bool   // refuses measured requests, as a strict budget does
	contracts string // the header; "" is a server from before measurements
	ignores   bool   // admits measured requests without computing a bound
}

func newMeterServer(t testing.TB) *meterServer {
	s := &meterServer{t: t, holds: map[string]int64{}, highest: map[string]int64{}, lease: 10 * time.Minute,
		bound: 1000, quality: "provisional", contracts: "measurement=1, report=1"}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/admissions", s.admit)
	mux.HandleFunc("POST /v1/quotes", s.quote)
	mux.HandleFunc("POST /v1/admissions/{id}/topups", s.change)
	mux.HandleFunc("POST /v1/admissions/{id}/extend", s.change)
	mux.HandleFunc("POST /v1/ingest", s.ingest)
	s.Server = httptest.NewServer(mux)
	t.Cleanup(s.Close)
	return s
}

// decode reads a request body, and announces the contracts in the answer.
func (s *meterServer) decode(w http.ResponseWriter, body io.Reader, target any) {
	if s.contracts != "" {
		w.Header().Set(contractsHeader, s.contracts)
	}
	content, err := io.ReadAll(body)
	if err != nil {
		s.t.Error(err)
	}
	s.bodies = append(s.bodies, string(content))
	decoder := json.NewDecoder(strings.NewReader(string(content)))
	decoder.UseNumber()
	if err := decoder.Decode(target); err != nil {
		s.t.Errorf("bad request body: %v", err)
	}
}

// compute adds the bound of a measured request to an answer, or refuses the request.
func (s *meterServer) compute(w http.ResponseWriter, body, reply map[string]any) bool {
	refuse := func(status int, body any) bool {
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(body)
		return false
	}
	switch {
	case s.ignores:
		return true
	case s.contracts == "":
		return refuse(http.StatusUnprocessableEntity, map[string]any{"error": map[string]any{"code": "invalid_request", "message": "bound_nano: Field required"}})
	case s.unbounded || (body["require_verified"] == true && s.quality != "verified"):
		return refuse(http.StatusUnprocessableEntity, map[string]any{"error": map[string]any{
			"code": "unbounded_request", "message": "no bound", "reasons": []string{"prices are not verified"},
		}})
	}
	reply["bound_nano"], reply["bound_quality"], reply["reasons"], reply["rates"] = s.bound, s.quality, []string{"because"}, nil
	return true
}

func (s *meterServer) fails(w http.ResponseWriter) bool {
	status := s.status
	if s.failures > 0 {
		s.failures--
		status = http.StatusServiceUnavailable
	}
	if status != 0 {
		w.WriteHeader(status)
	}
	return status != 0
}

func (s *meterServer) quote(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var body map[string]any
	s.decode(w, r.Body, &body)
	s.calls = append(s.calls, r.URL.Path)
	if s.fails(w) {
		return
	}
	s.quotes = append(s.quotes, body)
	reply := map[string]any{"model": "resolved", "input_tokens": 12, "output_tokens": 5}
	if s.compute(w, body, reply) {
		_ = json.NewEncoder(w).Encode(reply)
	}
}

func number(value any) int64 {
	n, _ := value.(json.Number).Int64()
	return n
}

func (s *meterServer) admit(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var body map[string]any
	s.decode(w, r.Body, &body)
	s.calls = append(s.calls, r.URL.Path)
	if s.fails(w) {
		return
	}
	s.admissions = append(s.admissions, body)
	id := body["reservation_id"].(string)
	reply, bound := map[string]any{}, s.bound
	if _, measured := body["measurements"]; !measured {
		bound = number(body["bound_nano"])
	} else if !s.compute(w, body, reply) {
		return
	}
	if !s.deny {
		s.holds[id] = bound
	}
	s.answer(w, id, bound, reply)
}

func (s *meterServer) change(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var body map[string]any
	s.decode(w, r.Body, &body)
	id := r.PathValue("id")
	s.calls = append(s.calls, r.URL.Path)
	if amount, isTopUp := body["amount_nano"]; isTopUp && !s.deny {
		s.holds[id] += number(amount)
	}
	s.answer(w, id, s.holds[id], map[string]any{})
}

func (s *meterServer) answer(w http.ResponseWriter, id string, hold int64, reply map[string]any) {
	maps.Copy(reply, map[string]any{
		"reservation_id": id, "decision": "admitted", "state": "HELD", "hold_nano": hold,
		"deadline": time.Now().Add(s.lease), "denied_node": nil, "denied_reason": nil, "replay": false,
	})
	if s.deny {
		reply["decision"], reply["state"], reply["denied_node"], reply["denied_reason"] = "denied", "DENIED", uuid7.New(), "insufficient_headroom"
	}
	_ = json.NewEncoder(w).Encode(reply)
}

func (s *meterServer) ingest(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.down {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	if r.Header.Get("Authorization") != "Bearer test-key" || r.Header.Get("Content-Encoding") != "gzip" {
		s.t.Errorf("bad ingest headers: %v", r.Header)
	}
	reader, err := gzip.NewReader(r.Body)
	if err != nil {
		s.t.Error(err)
		return
	}
	var facts []map[string]any
	if s.decode(w, reader, &facts); len(facts) == 0 {
		s.t.Error("empty batch")
		return
	}
	instance := facts[0]["instance_id"].(string)
	for _, item := range facts {
		if seq := number(item["local_seq"]); seq > s.highest[instance] {
			if seq != s.highest[instance]+1 {
				s.t.Errorf("gap before fact %d of %s", seq, instance)
			}
			s.highest[instance] = seq
			s.facts = append(s.facts, item)
		}
	}
	_ = json.NewEncoder(w).Encode(map[string]any{"instance_id": instance, "local_seq": facts[len(facts)-1]["local_seq"]})
}

func (s *meterServer) set(change func(*meterServer)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	change(s)
}

// called returns the paths of all admission calls.
func (s *meterServer) called() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.calls)
}

// received returns everything that was sent to the server.
func (s *meterServer) received() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return strings.Join(s.bodies, "\n")
}

func (s *meterServer) admission(index int) map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.admissions[index]
}

func (s *meterServer) held(id string) int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.holds[id]
}

// of returns the facts of one kind, or all kinds if kind is "".
func (s *meterServer) of(kind string) []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.DeleteFunc(slices.Clone(s.facts), func(item map[string]any) bool { return kind != "" && item["kind"] != kind })
}

func kinds(facts []map[string]any) []string {
	names := make([]string, len(facts))
	for i, item := range facts {
		names[i] = item["kind"].(string)
	}
	return names
}

func newClient(t testing.TB, server *meterServer, change func(*Config)) *Client {
	t.Helper()
	config := Config{
		ServerURL: server.URL, APIKey: "test-key", SpoolDir: t.TempDir(), AdmissionTimeout: 2 * time.Second,
		OnError: func(err error) { t.Logf("reported: %v", err) },
	}
	if change != nil {
		change(&config)
	}
	client, err := New(config)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = client.Close(ctx)
	})
	return client
}

func flush(t testing.TB, client *Client) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := client.Flush(ctx); err != nil {
		t.Fatal(err)
	}
}

func expectKinds(t testing.TB, server *meterServer, want ...string) {
	t.Helper()
	if got := kinds(server.of("")); !slices.Equal(got, want) {
		t.Errorf("facts: got %v, want %v", got, want)
	}
}
