package usagegate

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math/big"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/money"
	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

// The fixtures in contracts/conformance are shared by every UsageGate SDK. They live outside this
// module, so the tests skip in a downloaded module; USAGEGATE_REQUIRE_CONFORMANCE=1 forbids that.
func fixtureBytes(t *testing.T, name string) []byte {
	t.Helper()
	dir := os.Getenv("USAGEGATE_CONFORMANCE_DIR")
	if dir == "" {
		dir = filepath.Join("..", "..", "contracts", "conformance")
	}
	content, err := os.ReadFile(filepath.Join(dir, name))
	if errors.Is(err, os.ErrNotExist) && os.Getenv("USAGEGATE_REQUIRE_CONFORMANCE") != "1" {
		t.Skipf("conformance fixtures are not available: %v", err)
	}
	if err != nil {
		t.Fatal(err)
	}
	return content
}

func fixture(t *testing.T, name string, target any) {
	t.Helper()
	if err := json.Unmarshal(fixtureBytes(t, name), target); err != nil {
		t.Fatalf("%s: %v", name, err)
	}
}

// nonEmpty guards against fixtures that were renamed and would silently test nothing.
func nonEmpty(t *testing.T, lengths ...int) {
	t.Helper()
	if slices.Contains(lengths, 0) {
		t.Fatalf("a fixture section is empty: %v", lengths)
	}
}

func nano(t *testing.T, text string) int64 {
	t.Helper()
	value, err := strconv.ParseInt(text, 10, 64)
	if err != nil {
		t.Fatal(err)
	}
	return value
}

func TestConformanceCategories(t *testing.T) {
	var manifest struct{ Categories []string }
	fixture(t, "manifest.json", &manifest)
	covered := []string{"money", "measurements", "usage", "streaming", "facts", "retry", "errors", "lifecycle"}
	// The server computes bounds and prices, and ai_sdk is about a TypeScript library.
	elsewhere := []string{"pricing", "bounds", "envelopes", "ai_sdk"}
	known := slices.Sorted(slices.Values(slices.Concat(covered, elsewhere)))
	if listed := slices.Sorted(slices.Values(manifest.Categories)); !slices.Equal(listed, known) {
		t.Fatalf("the manifest lists %v, this runner knows %v", listed, known)
	}
}

func TestConformanceMoney(t *testing.T) {
	var data struct {
		NanoFromUSD  []struct{ USD, Rounded string }       `json:"nano_from_usd"`
		LosslessJSON []struct{ JSON, Field, Value string } `json:"lossless_json"`
		FormatUSD    []struct {
			Nanos, Text string
			Places      int
		} `json:"format_usd"`
	}
	fixture(t, "money.json", &data)
	nonEmpty(t, len(data.NanoFromUSD), len(data.LosslessJSON), len(data.FormatUSD))
	for _, item := range data.NanoFromUSD {
		if converted, err := money.FromUSD(item.USD); err != nil || converted != nano(t, item.Rounded) {
			t.Errorf("usd %s: got %d (%v)", item.USD, converted, err)
		}
	}
	for _, item := range data.FormatUSD {
		if text := money.Format(nano(t, item.Nanos), item.Places); text != item.Text {
			t.Errorf("format %s/%d: got %s, want %s", item.Nanos, item.Places, text, item.Text)
		}
	}
	for _, item := range data.LosslessJSON {
		var decoded map[string]nanoNumber
		if err := json.Unmarshal([]byte(item.JSON), &decoded); err != nil || int64(decoded[item.Field]) != nano(t, item.Value) {
			t.Errorf("lossless %s: got %v (%v)", item.JSON, decoded, err)
		}
	}
}

// asJSON returns value as it is after a trip over the network.
func asJSON(t *testing.T, value any) any {
	t.Helper()
	encoded, err := canonical.Encode(value)
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := canonical.Decode(encoded)
	if err != nil {
		t.Fatal(err)
	}
	return decoded
}

// same compares decoded JSON. Decimal strings compare by value: 0.50 is 0.5.
func same(a, b any) bool {
	switch x := a.(type) {
	case map[string]any:
		y, ok := b.(map[string]any)
		return ok && maps.EqualFunc(x, y, same)
	case []any:
		y, ok := b.([]any)
		return ok && slices.EqualFunc(x, y, same)
	case string:
		y, ok := b.(string)
		if !ok || x == y {
			return ok
		}
		m, first := new(big.Rat).SetString(x)
		n, second := new(big.Rat).SetString(y)
		return first && second && m.Cmp(n) == 0
	}
	return a == b
}

func decoded(t *testing.T, raw json.RawMessage) any {
	t.Helper()
	value, err := canonical.Decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	return value
}

func TestConformanceMeasurements(t *testing.T) {
	var data struct {
		Cases, Errors []struct {
			ID, Provider, API string
			Request, Expected json.RawMessage
		}
	}
	fixture(t, "measurements.json", &data)
	nonEmpty(t, len(data.Cases), len(data.Errors))
	for _, item := range data.Cases {
		bound, err := RequestBound(item.Provider, item.API, item.Request)
		if err != nil {
			t.Errorf("%s: %v", item.ID, err)
			continue
		}
		if got := asJSON(t, bound.measurement.Document()); !same(got, decoded(t, item.Expected)) {
			t.Errorf("%s: got %v, want %s", item.ID, got, item.Expected)
		}
	}
	for _, item := range data.Errors {
		var unbounded *pricing.UnboundedError
		if _, err := RequestBound(item.Provider, item.API, item.Request); !errors.As(err, &unbounded) || strings.Contains(err.Error(), "secret") {
			t.Errorf("%s: got %v", item.ID, err)
		}
	}
}

// checkReport compares the fields that a fixture names.
func checkReport(t *testing.T, id string, report *usage.Report, expected json.RawMessage) {
	t.Helper()
	document := asJSON(t, report.Document()).(map[string]any)
	want := decoded(t, expected).(map[string]any)
	nonEmpty(t, len(want))
	for name, value := range want {
		if !same(document[name], value) {
			t.Errorf("%s: %s is %v, want %v", id, name, document[name], value)
		}
	}
	if text := fmt.Sprint(document); strings.Contains(text, "PRIVATE") {
		t.Errorf("%s: the report has content: %s", id, text)
	}
}

func TestConformanceUsage(t *testing.T) {
	var data struct {
		Cases, Errors []struct {
			ID, Provider, API string
			Payload, Report   json.RawMessage
		}
	}
	fixture(t, "usage.json", &data)
	nonEmpty(t, len(data.Cases), len(data.Errors))
	// The errors are about counters that contradict each other. Only the server notices that.
	for _, item := range slices.Concat(data.Cases, data.Errors) {
		report, err := usage.FromResponse(item.Provider, item.API, item.Payload)
		if err != nil {
			t.Errorf("%s: %v", item.ID, err)
			continue
		}
		if item.Report != nil {
			checkReport(t, item.ID, report, item.Report)
		}
	}
	for _, item := range data.Cases {
		nonEmpty(t, len(item.Report))
	}
}

func TestConformanceStreaming(t *testing.T) {
	var data struct {
		Cases []struct {
			ID, Provider, API string
			Interrupted       bool
			Events            []json.RawMessage
			Report            json.RawMessage
		}
	}
	fixture(t, "streaming.json", &data)
	nonEmpty(t, len(data.Cases))
	for _, item := range data.Cases {
		stream, err := usage.NewStream(item.Provider, item.API)
		if err != nil {
			t.Fatal(err)
		}
		for _, event := range item.Events {
			stream.Feed(event)
		}
		checkReport(t, item.ID, stream.Finish(item.Interrupted), item.Report)
	}
}

func TestCanonicalJSONMatchesOtherSDKs(t *testing.T) {
	// json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) in Python.
	value, err := canonical.Decode([]byte(`{"é":"<&>\u2028\u0001\b","a":[1,9007199254740993,null,true],"Z":{}}`))
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := canonical.Encode(value)
	want := "{\"Z\":{},\"a\":[1,9007199254740993,null,true],\"é\":\"<&>\u2028\\u0001\\b\"}"
	if err != nil || string(encoded) != want {
		t.Errorf("got %s (%v)", encoded, err)
	}
}
