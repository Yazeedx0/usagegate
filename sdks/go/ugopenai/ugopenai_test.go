package ugopenai

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/openai/openai-go/v4"
	"github.com/openai/openai-go/v4/option"
	"github.com/openai/openai-go/v4/responses"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
)

const chatJSON = `{"id":"c","object":"chat.completion","model":"gpt-4o-mini","service_tier":"default","choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"hello"}}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`

type provider struct {
	*httptest.Server
	calls  int
	counts []string
	bodies []string
}

func newProvider(t *testing.T, answer func(p *provider, w http.ResponseWriter)) *provider {
	p := &provider{}
	p.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		p.calls++
		p.counts = append(p.counts, r.Header.Get("X-Stainless-Retry-Count"))
		p.bodies = append(p.bodies, string(body))
		answer(p, w)
	}))
	t.Cleanup(p.Close)
	return p
}

func sendJSON(w http.ResponseWriter, status int, body string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func newOpenAI(t *testing.T, deny bool, p *provider) openai.Client {
	ug, guard := newUsageGate(t, deny, "openai", p.URL)
	return openai.NewClient(append(Options(ug, guard), option.WithAPIKey("k"), option.WithBaseURL(p.URL+"/v1/"), option.WithUnsafeAllowHTTP())...)
}

func chatParams() openai.ChatCompletionNewParams {
	return openai.ChatCompletionNewParams{
		Model: "gpt-4o-mini", MaxCompletionTokens: openai.Int(5),
		Messages: []openai.ChatCompletionMessageParamUnion{openai.UserMessage("hi")},
	}
}

func record(settled *[]usagegate.Settled) usagegate.Call {
	return usagegate.Call{OnSettled: func(s usagegate.Settled) { *settled = append(*settled, s) }}
}

func expectReport(t *testing.T, settled []usagegate.Settled, counters map[string]int64) {
	t.Helper()
	if len(settled) != 1 || settled[0].Outcome != usagegate.Reported || settled[0].Report == nil {
		t.Fatalf("settled: %+v", settled)
	}
	for name, want := range counters {
		if got := settled[0].Report.Counters()[name]; got != want {
			t.Errorf("%s: got %v, want %d", name, got, want)
		}
	}
}

func TestChatCompletionWithRetry(t *testing.T) {
	p := newProvider(t, func(p *provider, w http.ResponseWriter) {
		if p.calls == 1 {
			w.Header().Set("Retry-After-Ms", "1")
			sendJSON(w, 500, `{"error":{"type":"server_error","message":"x"}}`)
			return
		}
		sendJSON(w, 200, chatJSON)
	})
	client := newOpenAI(t, false, p)
	var settled []usagegate.Settled
	completion, err := client.Chat.Completions.New(usagegate.WithCall(t.Context(), record(&settled)), chatParams())
	if err != nil || completion.Choices[0].Message.Content != "hello" {
		t.Fatalf("got %+v (%v)", completion, err)
	}
	if strings.Join(p.counts, ",") != "0,1" {
		t.Errorf("retry counts: %v", p.counts)
	}
	expectReport(t, settled, map[string]int64{"prompt_tokens": 10, "completion_tokens": 4})
}

func TestChatStream(t *testing.T) {
	p := newProvider(t, func(_ *provider, w http.ResponseWriter) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o-mini","service_tier":"default","choices":[{"index":0,"delta":{"content":"hel"}}]}

data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o-mini","service_tier":"default","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}

data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o-mini","service_tier":"default","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}

data: [DONE]

`)
	})
	client := newOpenAI(t, false, p)
	var settled []usagegate.Settled
	stream := client.Chat.Completions.NewStreaming(usagegate.WithCall(t.Context(), record(&settled)), chatParams())
	defer stream.Close()
	accumulator := openai.ChatCompletionAccumulator{}
	for stream.Next() {
		accumulator.AddChunk(stream.Current())
	}
	if err := stream.Err(); err != nil || accumulator.Choices[0].Message.Content != "hello" {
		t.Fatalf("got %+v (%v)", accumulator.ChatCompletion, err)
	}
	if err := stream.Close(); err != nil {
		t.Error(err)
	}
	if !strings.Contains(p.bodies[0], `"include_usage":true`) {
		t.Errorf("request: %s", p.bodies[0])
	}
	expectReport(t, settled, map[string]int64{"prompt_tokens": 10, "completion_tokens": 4})
}

func TestResponsesStreamAndEmbeddings(t *testing.T) {
	p := newProvider(t, func(p *provider, w http.ResponseWriter) {
		if p.calls == 2 {
			sendJSON(w, 200, `{"object":"list","model":"text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.5]}],"usage":{"prompt_tokens":2,"total_tokens":2}}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `event: response.output_text.delta
data: {"type":"response.output_text.delta","sequence_number":1,"delta":"hello"}

event: response.completed
data: {"type":"response.completed","sequence_number":2,"response":{"id":"r","status":"completed","model":"gpt-4o-mini","service_tier":"default","output":[],"usage":{"input_tokens":9,"output_tokens":4,"total_tokens":13}}}

`)
	})
	client := newOpenAI(t, false, p)
	var settled []usagegate.Settled
	stream := client.Responses.NewStreaming(usagegate.WithCall(t.Context(), record(&settled)), responses.ResponseNewParams{
		Model: "gpt-4o-mini", MaxOutputTokens: openai.Int(5),
		Input: responses.ResponseNewParamsInputUnion{OfString: openai.String("hi")},
	})
	events := 0
	for stream.Next() {
		events++
	}
	if err := errors.Join(stream.Err(), stream.Close()); err != nil || events != 2 {
		t.Fatalf("%d events (%v)", events, err)
	}
	expectReport(t, settled, map[string]int64{"input_tokens": 9, "output_tokens": 4})

	settled = nil
	embeddings, err := client.Embeddings.New(usagegate.WithCall(t.Context(), record(&settled)), openai.EmbeddingNewParams{
		Model: "text-embedding-3-small", Input: openai.EmbeddingNewParamsInputUnion{OfString: openai.String("hi")},
	})
	if err != nil || embeddings.Data[0].Embedding.OfFloatArray[0] != 0.5 {
		t.Fatalf("got %+v (%v)", embeddings, err)
	}
	expectReport(t, settled, map[string]int64{"prompt_tokens": 2})
}

func TestErrorsKeepTheirTypes(t *testing.T) {
	p := newProvider(t, func(_ *provider, w http.ResponseWriter) {
		sendJSON(w, 400, `{"error":{"type":"invalid_request_error","code":"bad","message":"no"}}`)
	})
	client := newOpenAI(t, false, p)
	_, err := client.Chat.Completions.New(t.Context(), chatParams())
	var api *openai.Error
	if !errors.As(err, &api) || api.StatusCode != 400 || api.Code != "bad" || p.calls != 1 {
		t.Errorf("provider error: got %v after %d calls", err, p.calls)
	}
	denied := newOpenAI(t, true, p)
	_, err = denied.Chat.Completions.New(t.Context(), chatParams())
	var exceeded *usagegate.BudgetExceededError
	if !errors.As(err, &exceeded) || p.calls != 1 {
		t.Errorf("denial: got %v after %d calls", err, p.calls)
	}
}
