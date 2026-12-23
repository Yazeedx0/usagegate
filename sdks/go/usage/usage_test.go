package usage

import (
	"encoding/json"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
)

func feed(t *testing.T, provider, api string, events ...string) *Stream {
	t.Helper()
	stream, err := NewStream(provider, api)
	if err != nil {
		t.Fatal(err)
	}
	for _, event := range events {
		stream.Feed([]byte(event))
	}
	return stream
}

const (
	chatFinal    = `{"model":"m","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4}}`
	messageStart = `{"type":"message_start","message":{"model":"m","usage":{"input_tokens":20,"output_tokens":1}}}`
)

func TestUnreadableEventsAreCounted(t *testing.T) {
	for name, stream := range map[string]*Stream{
		"chat":     feed(t, OpenAI, ChatCompletions, `{broken`, chatFinal),
		"messages": feed(t, Anthropic, Messages, messageStart, `[1]`, `{"type":"message_delta","usage":{"output_tokens":7}}`, `{"type":"message_stop"}`),
	} {
		report := stream.Finish(false)
		if report.Unreadable() != 1 || report.Counters() == nil || !report.stream.ended || !report.stream.totals {
			t.Errorf("%s: got %+v", name, report)
		}
	}
	dropped := feed(t, OpenAI, ChatCompletions, chatFinal)
	dropped.Drop()
	if report := dropped.Finish(false); report.Unreadable() != 1 {
		t.Errorf("dropped event: got %+v", report)
	}
}

func TestFinishIsFinal(t *testing.T) {
	stream := feed(t, Anthropic, Messages, messageStart)
	first := stream.Finish(true)
	before := fmt.Sprint(first.Document())
	stream.Feed([]byte(`{"type":"message_stop"}`))
	stream.Drop()
	if again := stream.Finish(false); again != first || fmt.Sprint(again.Document()) != before {
		t.Errorf("got %s, then %v", before, again.Document())
	}
}

func TestMissingUsageIsNotZero(t *testing.T) {
	for _, item := range [][2]string{{OpenAI, ChatCompletions}, {OpenAI, Responses}, {OpenAI, Embeddings}, {Anthropic, Messages}, {Google, GenerateContent}} {
		for body, unreadable := range map[string]int64{
			`{"id":"x","usage":null}`: 0, `not JSON`: 1, ``: 1, `null`: 1, `[{}]`: 1,
			`{"usage":7,"usage_metadata":7}`: 1,
		} {
			report, err := FromResponse(item[0], item[1], []byte(body))
			if err != nil || report.Counters() != nil || report.Unreadable() != unreadable || report.Document()["usage"] != nil {
				t.Errorf("%v %q: got %+v (%v)", item, body, report, err)
			}
		}
	}
	if _, err := FromResponse(OpenAI, "batches", nil); err == nil {
		t.Error("an unknown API was accepted")
	}
	if _, err := NewStream(OpenAI, Embeddings); err == nil {
		t.Error("embeddings have no stream")
	}
}

func TestProviderWithACompatibleAPI(t *testing.T) {
	report, err := FromResponse("groq", ChatCompletions, []byte(chatFinal))
	if err != nil || report.Provider() != "groq" || report.Document()["protocol"] != OpenAI || report.Model() != "m" {
		t.Errorf("got %+v (%v)", report, err)
	}
}

func TestFieldsOfAnUnexpectedTypeAreAbsent(t *testing.T) {
	report, err := FromResponse(OpenAI, Responses, []byte(`{"model":7,"status":["x"],"service_tier":{"a":1},"output":["text",{"type":3},{"type":"message"}],"usage":{"input_tokens":3}}`))
	if err != nil || report.Model() != "" || report.status != "" || report.serviceTier != "" || report.Unreadable() != 0 {
		t.Errorf("got %+v (%v)", report, err)
	}
	if !maps.Equal(report.items, map[string]int64{"unrecognized": 2, "message": 1}) || report.Counters()["input_tokens"] != int64(3) {
		t.Errorf("got %v %v", report.items, report.Counters())
	}
	stream := feed(t, OpenAI, ChatCompletions, `{"choices":{"finish_reason":"stop"},"model":["x"],"error":null,"usage":{"prompt_tokens":1}}`)
	if report := stream.Finish(false); !report.stream.ended || report.stream.errored || report.Counters() == nil {
		t.Errorf("got %+v", report)
	}
}

func TestProjectionKeepsCountersOnly(t *testing.T) {
	for source, want := range map[string]map[string]any{
		`{"a":9007199254740993,"b":-9223372036854775807,"c":true,"d":null}`: {"a": int64(9007199254740993), "b": int64(-9223372036854775807), "c": true},
		// Numbers beyond int64 and fractions become text, so that no language rounds them.
		`{"a":9223372036854775808,"b":-9223372036854775808,"c":0.1,"d":1.5E3}`: {"a": "9223372036854775808", "b": "-9223372036854775808", "c": "0.1", "d": "1.5E3"},
		`{"a":1` + strings.Repeat("0", 64) + `}`:                               {"a": ""},
		`{"note":"PRIVATE text","speed":"fast","type":"PRIVATE text","service_tier":""}`: {
			"note": "", "speed": "fast", "type": "unrecognized", "service_tier": "",
		},
		`{"speed":-0.5,"type":0.5,"modality":[1e+5,7]}`: {"speed": "unrecognized", "type": "0.5", "modality": []any{"unrecognized", int64(7)}},
		`{"modality":["TEXT","two words",null]}`:        {"modality": []any{"TEXT", "unrecognized", nil}},
		// A quantity under a name that cannot be sent leaves a trace; other values do not.
		`{"PRIVATE name":5}`:                   {"unrecognized": int64(1)},
		`{"PRIVATE name":{"a":{"b":0.5}}}`:     {"unrecognized": int64(1)},
		`{"PRIVATE name":0,"9":"x","ü":false}`: {},
		`{"PRIVATE name":0.0,"9":-1}`:          {},
	} {
		if got, err := project(json.RawMessage(source)); err != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("%s: got %v (%v), want %v", source, got, err, want)
		}
	}
}

func TestProjectionIsLimited(t *testing.T) {
	object := func(fields int) string {
		names := make([]string, fields)
		for i := range names {
			names[i] = fmt.Sprintf(`"f%d":%d`, i, i)
		}
		return "{" + strings.Join(names, ",") + "}"
	}
	for source, readable := range map[string]bool{
		object(127):                     true,
		object(128):                     false,
		`{"a":{"b":{"c":{"d":1}}}}`:     true,
		`{"a":{"b":{"c":{"d":[1]}}}}`:   false,
		`{"a":` + object(128) + `}`:     false,
		`{"a":[[[1]]],"b":null,"c":""}`: true,
	} {
		if _, err := project(json.RawMessage(source)); (err == nil) != readable {
			t.Errorf("%.40s: got %v", source, err)
		}
	}
	// Each part is small enough, but not what they become together.
	stream := feed(t, Anthropic, Messages,
		`{"type":"message_start","message":{"usage":`+object(100)+`}}`,
		`{"type":"message_delta","usage":`+strings.ReplaceAll(object(100), `"f`, `"g`)+`}`)
	if report := stream.Finish(false); report.Unreadable() != 1 || len(report.Counters()) != 100 || report.stream.totals {
		t.Errorf("got %d counters, %+v", len(report.Counters()), report.stream)
	}
}

func TestOutputItemsAreLimited(t *testing.T) {
	var items []string
	for i := range 40 {
		items = append(items, fmt.Sprintf(`{"type":"kind_%02d"}`, i))
	}
	items = append(items, `{"type":"kind_39"}`, `{"type":"PRIVATE kind"}`)
	report, err := FromResponse(OpenAI, Responses, []byte(`{"output":[`+strings.Join(items, ",")+`]}`))
	if err != nil || len(report.items) != maxItemTypes || report.items["kind_39"] != 2 {
		t.Errorf("got %v (%v)", report.items, err)
	}
}

// labelled reports whether the fields with text hold identifiers only.
func labelled(value any, name string) bool {
	switch v := value.(type) {
	case string:
		return v == "" || !slices.Contains(labels, name) || wire.IsIdentifier(v)
	case []any:
		return !slices.ContainsFunc(v, func(item any) bool { return !labelled(item, name) })
	case map[string]any:
		for name, item := range v {
			if !labelled(item, name) {
				return false
			}
		}
	}
	return true
}

func FuzzReport(f *testing.F) {
	f.Add(0, []byte(chatFinal))
	f.Add(1, []byte(`{"status":"completed","usage":{"input_tokens":9,"input_tokens_details":{"cached_tokens":20},"output_tokens":4}}`))
	f.Add(1, []byte(`{"type":"response.completed","sequence_number":1.5,"response":{"model":"\u0000m"}}`))
	f.Add(3, []byte(`{"usage":{"input_tokens":-1,"output_tokens":9223372036854775807,"cache_read_input_tokens":1e3}}`))
	f.Add(0, []byte(`{"usage":{"speed":-0.5,"type":[1e+5,"a b"]}}`))
	f.Add(4, []byte(`{"usageMetadata":{"promptTokenCount":3,"totalTokenCount":1.5}}`))
	apis := []struct{ provider, api string }{
		{OpenAI, ChatCompletions}, {OpenAI, Responses}, {OpenAI, Embeddings}, {Anthropic, Messages}, {Google, GenerateContent},
	}
	f.Fuzz(func(t *testing.T, index int, body []byte) {
		target := apis[uint(index)%uint(len(apis))]
		report, err := FromResponse(target.provider, target.api, body)
		if err != nil {
			t.Fatal(err)
		}
		reports := []*Report{report}
		if target.api != Embeddings {
			stream, err := NewStream(target.provider, target.api)
			if err != nil {
				t.Fatal(err)
			}
			stream.Feed(body)
			stream.Feed(body)
			reports = append(reports, stream.Finish(true))
		}
		for _, report := range reports {
			// The server refuses a whole batch of facts if one report is not projected.
			encoded, err := canonical.Encode(report.Document())
			if err != nil {
				t.Fatalf("%s: %v", body, err)
			}
			if entries(report.Counters()) > maxEntries || strings.Contains(string(encoded), `\u0000`) || !labelled(report.Counters(), "") {
				t.Errorf("%s: got %s", body, encoded)
			}
		}
	})
}
