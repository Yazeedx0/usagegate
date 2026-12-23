package usage

import (
	"cmp"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strconv"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
)

// Names of providers and APIs in the UsageGate contract.
const (
	OpenAI    = "openai"
	Anthropic = "anthropic"
	Google    = "google"

	ChatCompletions = "chat.completions"
	Responses       = "responses"
	Embeddings      = "embeddings"
	Messages        = "messages"
	GenerateContent = "generate_content"
)

func newReader(provider, api string) (reader, error) {
	start := func(protocol string) collected {
		return collected{report: Report{provider: provider, api: api, protocol: protocol, items: map[string]int64{}}}
	}
	switch api {
	case ChatCompletions, Embeddings:
		return &chatReader{start(OpenAI)}, nil
	case Responses:
		return &responsesReader{collected: start(OpenAI), lastSequence: -1}, nil
	case Messages:
		return &messagesReader{collected: start(Anthropic)}, nil
	case GenerateContent:
		return &geminiReader{start(Google)}, nil
	default:
		return nil, fmt.Errorf("usage: no reader for %s/%s", provider, api)
	}
}

// ----------------------------------------------------------------------------------------- OpenAI

type openAIAnswer struct {
	Model       text            `json:"model"`
	ServiceTier text            `json:"service_tier"`
	Status      text            `json:"status"`
	Usage       json.RawMessage `json:"usage"`
	Output      []struct {
		Type text `json:"type"`
	} `json:"output"`
}

func (c *collected) readOpenAI(answer *openAIAnswer) {
	c.nameModel(answer.Model)
	c.report.serviceTier = wire.Label(string(answer.ServiceTier))
	c.snapshot(answer.Usage)
}

// chatReader also reads embeddings, which have no stream.
//
// OpenAI sends the usage of a chat stream only in one last chunk without choices. Some compatible
// providers repeat it in every chunk, as a running total. So it covers the whole answer only if it
// came with or after a finish reason, or in a chunk without choices.
type chatReader struct{ collected }

func (r *chatReader) respond(body []byte) {
	var answer openAIAnswer
	if !decode(body, &answer) {
		r.unreadable()
		return
	}
	r.readOpenAI(&answer)
}

func (r *chatReader) consume(data []byte) {
	var event struct {
		Model       text            `json:"model"`
		ServiceTier text            `json:"service_tier"`
		Error       flag            `json:"error"`
		Usage       json.RawMessage `json:"usage"`
		Choices     []struct {
			FinishReason text `json:"finish_reason"`
		} `json:"choices"`
	}
	if !decode(data, &event) {
		r.unreadable()
		return
	}
	r.nameModel(event.Model)
	if r.report.serviceTier == "" {
		r.report.serviceTier = wire.Label(string(event.ServiceTier))
	}
	r.errored = r.errored || bool(event.Error)
	for _, choice := range event.Choices {
		r.ended = r.ended || choice.FinishReason != ""
	}
	r.ended = r.ended || (!absent(event.Usage) && len(event.Choices) == 0)
	if r.snapshot(event.Usage) {
		r.totals = r.ended
	}
}

// responsesReader: only the terminal event of a stream holds a response object with usage, also if
// the response failed or is incomplete. Events are numbered; repeated numbers are duplicates.
type responsesReader struct {
	collected
	lastSequence int64
}

func (r *responsesReader) respond(body []byte) {
	var answer openAIAnswer
	if !decode(body, &answer) {
		r.unreadable()
		return
	}
	r.read(&answer)
}

func (r *responsesReader) read(answer *openAIAnswer) {
	r.readOpenAI(answer)
	r.report.status = wire.Label(string(answer.Status))
	items := map[string]int64{}
	for _, item := range answer.Output {
		items[cmp.Or(wire.Label(string(item.Type)), wire.Unrecognized)]++
	}
	r.report.items = commonest(items)
}

// maxItemTypes limits the types of output items in a report. No API has nearly as many.
const maxItemTypes = 32

func commonest(items map[string]int64) map[string]int64 {
	types := slices.SortedFunc(maps.Keys(items), func(a, b string) int {
		return cmp.Or(cmp.Compare(items[b], items[a]), cmp.Compare(a, b))
	})
	for i, kind := range types {
		if items[kind] = min(items[kind], maxCount); i >= maxItemTypes {
			delete(items, kind)
		}
	}
	return items
}

func (r *responsesReader) consume(data []byte) {
	var event struct {
		Sequence json.RawMessage      `json:"sequence_number"`
		Type     text                 `json:"type"`
		Response nested[openAIAnswer] `json:"response"`
	}
	if !decode(data, &event) {
		r.unreadable()
		return
	}
	if !absent(event.Sequence) {
		sequence, err := strconv.ParseInt(string(event.Sequence), 10, 64)
		if err != nil {
			r.unreadable()
			return
		}
		if sequence <= r.lastSequence {
			return
		}
		r.lastSequence = sequence
	}
	r.nameModel(event.Response.fields.Model)
	switch event.Type {
	case "error":
		r.errored = true
	case "response.completed", "response.incomplete", "response.failed":
		if !event.Response.present {
			r.unreadable()
			return
		}
		r.read(&event.Response.fields)
		r.ended, r.totals = true, r.report.usage != nil
	}
}

// -------------------------------------------------------------------------------------- Anthropic

type message struct {
	Model text            `json:"model"`
	Usage json.RawMessage `json:"usage"`
}

// messagesReader: message_start holds the input and cache counters and a first output count. Every
// message_delta holds cumulative counters, so a field replaces its earlier value and is never
// added. The counters are totals only after a message_delta.
type messagesReader struct {
	collected
	started bool
}

func (r *messagesReader) respond(body []byte) {
	var answer message
	if !decode(body, &answer) {
		r.unreadable()
		return
	}
	r.nameModel(answer.Model)
	r.snapshot(answer.Usage)
}

func (r *messagesReader) consume(data []byte) {
	var event struct {
		Type    text            `json:"type"`
		Message nested[message] `json:"message"`
		Usage   json.RawMessage `json:"usage"`
	}
	if !decode(data, &event) {
		r.unreadable()
		return
	}
	switch event.Type {
	case "message_start":
		if !r.started {
			r.started = true
			r.nameModel(event.Message.fields.Model)
			r.merge(event.Message.fields.Usage)
		}
	case "message_delta":
		if !r.ended {
			r.totals = r.merge(event.Usage) || r.totals
		}
	case "message_stop":
		r.ended = true
	case "error":
		r.errored = true
	}
}

func (r *messagesReader) merge(raw json.RawMessage) bool {
	before := r.report.usage
	if !r.snapshot(raw) {
		return false
	}
	merged := map[string]any{}
	maps.Copy(merged, before)
	maps.Copy(merged, r.report.usage)
	if entries(merged) > maxEntries {
		r.report.usage = before
		r.unreadable()
		return false
	}
	r.report.usage = merged
	return true
}

// ----------------------------------------------------------------------------------------- Gemini

// geminiReader reads both spellings: snake_case of the SDKs and camelCase of the REST API. Any
// chunk of a stream may hold usage, as a cumulative snapshot. It covers the whole answer if it came
// with a finish reason or after one.
type geminiReader struct{ collected }

type geminiAnswer struct {
	Model      text            `json:"model_version"`
	ModelREST  text            `json:"modelVersion"`
	Usage      json.RawMessage `json:"usage_metadata"`
	UsageREST  json.RawMessage `json:"usageMetadata"`
	Candidates []struct {
		Finish     text `json:"finish_reason"`
		FinishREST text `json:"finishReason"`
	} `json:"candidates"`
}

func (r *geminiReader) respond(body []byte) { r.read(body) }

// read reports whether the answer, or the chunk of a stream, had readable usage.
func (r *geminiReader) read(data []byte) bool {
	var answer geminiAnswer
	if !decode(data, &answer) {
		r.unreadable()
		return false
	}
	r.nameModel(answer.Model, answer.ModelREST)
	for _, candidate := range answer.Candidates {
		r.ended = r.ended || candidate.Finish != "" || candidate.FinishREST != ""
	}
	usage := answer.Usage
	if absent(usage) {
		usage = answer.UsageREST
	}
	return r.snapshot(usage)
}

func (r *geminiReader) consume(data []byte) {
	if r.read(data) {
		r.totals = r.ended
	}
}
