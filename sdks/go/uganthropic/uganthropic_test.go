package uganthropic

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/anthropics/anthropic-sdk-go"
	"github.com/anthropics/anthropic-sdk-go/option"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
)

const messageJSON = `{"id":"m","type":"message","role":"assistant","model":"claude-3-5-haiku-20241022","content":[{"type":"text","text":"hello"}],"stop_reason":"end_turn","usage":{"input_tokens":20,"cache_read_input_tokens":10,"cache_creation_input_tokens":0,"output_tokens":7,"service_tier":"standard"}}`

func newAnthropic(t *testing.T, deny bool, answer func(call int, w http.ResponseWriter)) (anthropic.Client, *[]string) {
	counts := &[]string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		*counts = append(*counts, r.Header.Get("X-Stainless-Retry-Count"))
		answer(len(*counts), w)
	}))
	t.Cleanup(server.Close)
	ug, guard := newUsageGate(t, deny, "anthropic", server.URL)
	return anthropic.NewClient(append(Options(ug, guard), option.WithAPIKey("k"), option.WithBaseURL(server.URL))...), counts
}

func params() anthropic.MessageNewParams {
	return anthropic.MessageNewParams{
		Model: "claude-3-5-haiku-latest", MaxTokens: 5,
		Messages: []anthropic.MessageParam{anthropic.NewUserMessage(anthropic.NewTextBlock("hi"))},
	}
}

func record(settled *[]usagegate.Settled) usagegate.Call {
	return usagegate.Call{OnSettled: func(s usagegate.Settled) { *settled = append(*settled, s) }}
}

func TestMessageWithRetry(t *testing.T) {
	client, counts := newAnthropic(t, false, func(call int, w http.ResponseWriter) {
		w.Header().Set("Content-Type", "application/json")
		if call == 1 {
			w.Header().Set("Retry-After-Ms", "1")
			w.WriteHeader(529)
			_, _ = io.WriteString(w, `{"type":"error","error":{"type":"overloaded_error","message":"x"}}`)
			return
		}
		_, _ = io.WriteString(w, messageJSON)
	})
	var settled []usagegate.Settled
	message, err := client.Messages.New(usagegate.WithCall(t.Context(), record(&settled)), params())
	if err != nil || message.Content[0].Text != "hello" {
		t.Fatalf("got %+v (%v)", message, err)
	}
	if strings.Join(*counts, ",") != "0,1" {
		t.Errorf("retry counts: %v", *counts)
	}
	if len(settled) != 1 || settled[0].Outcome != usagegate.Reported || settled[0].Report.Counters()["cache_read_input_tokens"] != int64(10) {
		t.Errorf("settled: %+v", settled)
	}
}

func TestMessageStream(t *testing.T) {
	events := []string{
		`{"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"claude-3-5-haiku-20241022","content":[],"usage":{"input_tokens":20,"cache_read_input_tokens":10,"cache_creation_input_tokens":0,"output_tokens":1,"service_tier":"standard"}}}`,
		`{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`,
		`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}`,
		`{"type":"content_block_stop","index":0}`,
		`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}`,
		`{"type":"message_stop"}`,
	}
	for name, item := range map[string]struct {
		read   int   // events the caller reads before it closes the stream
		output int64 // the output tokens known by then
	}{"drained": {100, 7}, "closed early": {1, 1}} {
		t.Run(name, func(t *testing.T) {
			proceed := make(chan struct{})
			client, _ := newAnthropic(t, false, func(_ int, w http.ResponseWriter) {
				w.Header().Set("Content-Type", "text/event-stream")
				for i, event := range events {
					if i == item.read {
						w.(http.Flusher).Flush()
						<-proceed
					}
					kind := strings.Split(event, `"`)[3]
					_, _ = io.WriteString(w, "event: "+kind+"\ndata: "+event+"\n\n")
				}
			})
			var settled []usagegate.Settled
			stream := client.Messages.NewStreaming(usagegate.WithCall(t.Context(), record(&settled)), params())
			message := anthropic.Message{}
			for read := 0; read < item.read && stream.Next(); read++ {
				if err := message.Accumulate(stream.Current()); err != nil {
					t.Fatal(err)
				}
			}
			if err := errors.Join(stream.Err(), stream.Close()); err != nil {
				t.Fatal(err)
			}
			close(proceed)
			if len(settled) != 1 || settled[0].Outcome != usagegate.Reported || settled[0].Report.Counters()["output_tokens"] != item.output {
				t.Errorf("settled: %+v", settled)
			}
			if item.read == 100 && message.Content[0].Text != "hello" {
				t.Errorf("message: %+v", message)
			}
		})
	}
}

func TestDenialKeepsItsType(t *testing.T) {
	client, counts := newAnthropic(t, true, func(int, http.ResponseWriter) {})
	_, err := client.Messages.New(t.Context(), params())
	var exceeded *usagegate.BudgetExceededError
	if !errors.As(err, &exceeded) || len(*counts) != 0 {
		t.Errorf("got %v after %d calls", err, len(*counts))
	}
	var unguarded *usagegate.UnguardedRequestError
	if _, err := client.Messages.CountTokens(t.Context(), anthropic.MessageCountTokensParams{Model: params().Model, Messages: params().Messages}); !errors.As(err, &unguarded) {
		t.Errorf("token counting: got %v", err)
	}
}
