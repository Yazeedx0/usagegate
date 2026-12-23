package measure

import (
	"slices"
	"strings"
	"testing"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

var apis = []struct{ provider, api string }{
	{usage.OpenAI, usage.ChatCompletions}, {usage.OpenAI, usage.Responses}, {usage.OpenAI, usage.Embeddings},
	{usage.Anthropic, usage.Messages}, {usage.Google, usage.GenerateContent},
}

func TestTokenIDsAreIntegers(t *testing.T) {
	for body, readable := range map[string]bool{
		`{"model":"e","input":[1,2]}`: true, `{"model":"e","input":[[1],[2,3]]}`: true,
		`{"model":"e","input":[1,0.5]}`: false, `{"model":"e","input":[[1,true]]}`: false, `{"model":"e","input":{}}`: false, `{"model":"e"}`: false,
	} {
		if m, err := Request(usage.OpenAI, usage.Embeddings, []byte(body)); (err == nil) != readable {
			t.Errorf("%s: got %+v (%v)", body, m, err)
		}
	}
}

func TestRequestedOfAnUnmeasuredRequest(t *testing.T) {
	body := `{"service_tier":"two words","speed":"fast","inference_geo":null}`
	if got := Requested(usage.Messages, []byte(body)); len(got) != 2 || got["service_tier"] != "unrecognized" || got["speed"] != "fast" {
		t.Errorf("got %v", got)
	}
	if got := Requested(usage.Messages, []byte(`not JSON`)); len(got) != 0 {
		t.Errorf("got %v", got)
	}
}

// FuzzRequest: a request of any form is measured or refused, and what is sent about it is valid.
func FuzzRequest(f *testing.F) {
	f.Add(0, []byte(`{"model":"m","messages":[{"role":"user","content":[{"type":"text","text":"é\u0001"}]}],"n":2,"tools":[{"type":["a"]}]}`))
	f.Add(1, []byte(`{"model":"m","input":[{"type":{"a":1}}],"instructions":7,"service_tier":"flex"}`))
	f.Add(2, []byte(`{"model":"m","input":[[1,2],"a"]}`))
	f.Add(3, []byte(`{"model":"m","system":[{"cache_control":{"ttl":"1h"}}],"compaction":{},"fallbacks":"default","max_tokens":-1}`))
	f.Add(4, []byte(`{"model":"m","config":{"tools":[{"functionDeclarations":[{}]}],"responseModalities":["audio",1]},"contents":"x"}`))
	f.Fuzz(func(t *testing.T, index int, body []byte) {
		target := apis[uint(index)%uint(len(apis))]
		m, err := Request(target.provider, target.api, body)
		if err != nil {
			return
		}
		for name, value := range m.Requested {
			if !wire.IsIdentifier(value) {
				t.Errorf("%s: %s is %q", body, name, value)
			}
		}
		encoded, err := canonical.Encode(m.Document())
		switch {
		case err != nil:
			t.Fatal(err)
		case m.TextBytes < 0 || m.TextBytes > maxSize || m.Choices < 1 || m.Choices > maxChoices || !slices.IsSorted(m.Unsupported):
			t.Errorf("%s: got %s", body, encoded)
		case strings.Contains(string(encoded), "null") && m.OutputCap != nil:
			t.Errorf("%s: a field is missing in %s", body, encoded)
		}
	})
}
