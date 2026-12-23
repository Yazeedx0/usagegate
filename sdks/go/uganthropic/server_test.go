package uganthropic

import (
	"compress/gzip"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
)

// newUsageGate returns a client of a stub server that admits (or denies) measured requests and
// acknowledges everything, and the guard options for a provider at address.
func newUsageGate(t *testing.T, deny bool, provider, address string) (*usagegate.Client, usagegate.GuardOptions) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("UsageGate-Contracts", "measurement=1, report=1")
		if r.URL.Path == "/v1/ingest" {
			var facts []map[string]any
			if reader, err := gzip.NewReader(r.Body); err != nil || json.NewDecoder(reader).Decode(&facts) != nil {
				t.Errorf("bad batch")
				return
			}
			last := facts[len(facts)-1]
			_ = json.NewEncoder(w).Encode(map[string]any{"instance_id": last["instance_id"], "local_seq": last["local_seq"]})
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		id, _ := body["reservation_id"].(string)
		if id == "" {
			id = strings.Split(r.URL.Path, "/")[3]
		}
		reply := map[string]any{
			"reservation_id": id, "decision": "admitted", "state": "HELD", "hold_nano": "1000000000000",
			"bound_nano": 1000, "bound_quality": "provisional", "reasons": []string{},
			"deadline": time.Now().Add(time.Hour), "replay": false,
		}
		if deny {
			reply["decision"], reply["denied_reason"] = "denied", "insufficient_headroom"
		}
		_ = json.NewEncoder(w).Encode(reply)
	}))
	t.Cleanup(server.Close)
	ug, err := usagegate.New(usagegate.Config{
		ServerURL: server.URL, APIKey: "test-key", SpoolDir: t.TempDir(), OnError: func(err error) { t.Error(err) },
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := ug.Close(ctx); err != nil {
			t.Errorf("close: %v", err)
		}
	})
	target, err := url.Parse(address)
	if err != nil {
		t.Fatal(err)
	}
	return ug, usagegate.GuardOptions{Hosts: map[string]string{target.Host: provider}}
}
