// Package measure reduces a provider request to what the server computes a bound from: sizes and
// price-relevant parameters. The content of the request is read here and goes no further, also not
// into error messages.
package measure

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"unicode/utf8"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

const (
	version    = 1
	maxSize    = 1_000_000_000_000
	maxChoices = 1_000_000
	maxDepth   = 64
)

// What a request can use that no bound covers.
const (
	multimodalInput = "multimodal_input"
	serverTools     = "server_tools"
	serverContext   = "server_context"
	audioOutput     = "audio_output"
	predictedOutput = "predicted_output"
	reasoningReplay = "reasoning_replay"
	cachePricing    = "cache_pricing"
	cacheStorage    = "cache_storage"
)

// Measurement is the measured form of one request. It holds sizes, never content.
type Measurement struct {
	Provider, API, Model string
	// Protocol is the provider whose request schema the request follows. It differs from Provider
	// for compatible APIs.
	Protocol string
	// TextBytes counts the UTF-8 bytes of what the model reads. No tokenizer yields more tokens
	// than bytes, which is what makes it a bound.
	TextBytes         int64
	Messages          int64
	Tools             int64
	TokenIDs          int64
	OutputCap         *int64
	Choices           int64
	ReasoningDisabled bool
	CacheWrites       []string
	Requested         map[string]string
	Unsupported       []string
}

// Document returns the wire form. Every field is present: the server must not read a missing
// number as zero. Provider, API and model travel beside it.
func (m *Measurement) Document() map[string]any {
	var outputCap any
	if m.OutputCap != nil {
		outputCap = *m.OutputCap
	}
	return map[string]any{
		"v": version, "protocol": m.Protocol, "text_bytes": m.TextBytes, "messages": m.Messages, "tools": m.Tools,
		"token_ids": m.TokenIDs, "output_cap": outputCap, "choices": m.Choices, "reasoning_disabled": m.ReasoningDisabled,
		"cache_writes": m.CacheWrites, "requested": m.Requested, "unsupported": m.Unsupported,
	}
}

type object = map[string]any

// Request measures a request, given as its JSON body. The API decides how it is read, so a
// provider with a compatible API is measured like the one that defined it.
func Request(provider, api string, body []byte) (*Measurement, error) {
	request, err := canonical.DecodeObject(body)
	if err != nil {
		return nil, errors.New("the request body is not a JSON object")
	}
	m := measurer{Measurement: Measurement{Provider: provider, API: api, Choices: 1}, request: request}
	switch api {
	case usage.ChatCompletions:
		m.openAIChat()
	case usage.Responses:
		m.openAIResponses()
	case usage.Embeddings:
		m.openAIEmbeddings()
	case usage.Messages:
		m.anthropicMessages()
	case usage.GenerateContent:
		m.geminiGenerate()
	default:
		return nil, fmt.Errorf("no way to measure a request to %s/%s", provider, api)
	}
	m.Model, _ = request["model"].(string)
	if m.Model == "" || utf8.RuneCountInString(m.Model) > wire.NameLimit {
		m.fail("the request has no model name of 1 to %d characters", wire.NameLimit)
	}
	for _, size := range []int64{m.TextBytes, m.Messages, m.Tools, m.TokenIDs} {
		if size > maxSize {
			m.fail("the request is too large to measure")
		}
	}
	m.requested(func(field string) { m.fail("%s must be a short identifier", field) })
	slices.Sort(m.Unsupported)
	m.Unsupported = slices.Compact(m.Unsupported)
	return &m.Measurement, m.err
}

// Requested returns the price-relevant parameters of a request that is not measured, because the
// caller vouches for its bound. A value that is no identifier becomes a marker without a price.
func Requested(api string, body []byte) map[string]string {
	request, err := canonical.DecodeObject(body)
	if err != nil {
		return nil
	}
	m := measurer{Measurement: Measurement{API: api}, request: request}
	m.requested(func(string) {})
	return m.Measurement.Requested
}

// measurer fills a measurement. The first error sticks.
type measurer struct {
	Measurement
	request object
	err     error
}

func (m *measurer) fail(format string, args ...any) {
	if m.err == nil {
		m.err = fmt.Errorf(format, args...)
	}
}

func (m *measurer) unsupported(feature string, used bool) {
	if used {
		m.Unsupported = append(m.Unsupported, feature)
	}
}

// parameters are the price-relevant fields of each API, in their alternative spellings.
var parameters = map[string]map[string][]string{
	usage.ChatCompletions: {"service_tier": {"service_tier"}},
	usage.Responses:       {"service_tier": {"service_tier"}},
	usage.Messages:        {"service_tier": {"service_tier"}, "speed": {"speed"}, "inference_geo": {"inference_geo"}},
	usage.GenerateContent: {"service_tier": {"service_tier", "serviceTier"}},
}

func (m *measurer) requested(invalid func(field string)) {
	source := m.request
	if m.API == usage.GenerateContent {
		source, _ = geminiConfig(m.request)
	}
	m.Requested = map[string]string{}
	for attribute, names := range parameters[m.API] {
		value := first(source, names...)
		if value == nil {
			value = first(m.request, names...) // the REST API of Google has it beside generationConfig
		}
		if value == nil {
			continue
		}
		text, _ := value.(string)
		if !wire.IsIdentifier(text) {
			invalid(attribute)
			text = wire.Unrecognized
		}
		m.Requested[attribute] = text
	}
}

// ------------------------------------------------------------------------------------------ sizes

// jsonFields hold tool arguments or results as JSON of the caller's own shape: Anthropic
// tool_use.input, Gemini functionCall.args and functionResponse.response, OpenAI-compatible
// arguments and output given as objects.
var jsonFields = []string{"input", "args", "response", "arguments", "output"}

// text counts messages: every string, number and boolean. Their own field names are framing.
func (m *measurer) text(value any, depth int) {
	if !m.descend(depth) {
		return
	}
	switch v := value.(type) {
	case string:
		m.TextBytes += int64(len(v))
	case json.Number:
		m.TextBytes += int64(len(v))
	case bool:
		m.TextBytes += int64(len(strconv.FormatBool(v)))
	case []any:
		for _, item := range v {
			m.text(item, depth+1)
		}
	case object:
		for name, item := range v {
			if slices.Contains(jsonFields, name) && isStructure(item) {
				m.json(item)
			} else {
				m.text(item, depth+1)
			}
		}
	}
}

func isStructure(value any) bool {
	switch value.(type) {
	case object, []any:
		return true
	}
	return false
}

// json counts schemas and arguments as compact JSON: names and punctuation are part of what the
// model reads.
func (m *measurer) json(values ...any) {
	for _, value := range values {
		if value != nil {
			m.TextBytes += m.encoded(value, 0)
		}
	}
}

// encoded is the length of value as compact JSON in UTF-8, without unnecessary escapes.
func (m *measurer) encoded(value any, depth int) int64 {
	if !m.descend(depth) {
		return 0
	}
	switch v := value.(type) {
	case string:
		return quoted(v)
	case json.Number:
		return int64(len(v))
	case bool:
		return int64(len(strconv.FormatBool(v)))
	case []any:
		total := int64(len("[]") + max(0, len(v)-1))
		for _, item := range v {
			total += m.encoded(item, depth+1)
		}
		return total
	case object:
		total := int64(len("{}") + max(0, len(v)-1))
		for name, item := range v {
			total += quoted(name) + int64(len(":")) + m.encoded(item, depth+1)
		}
		return total
	default:
		return int64(len("null"))
	}
}

func quoted(text string) int64 {
	total := len(text) + len(`""`)
	for i := range len(text) {
		switch c := text[i]; {
		case c == '"', c == '\\', c == '\n', c == '\r', c == '\t', c == '\b', c == '\f':
			total += len(`\n`) - 1
		case c < 0x20:
			total += len(`\u0000`) - 1
		}
	}
	return int64(total)
}

// descend refuses nesting that no provider accepts.
func (m *measurer) descend(depth int) bool {
	if depth > maxDepth {
		m.fail("request nesting too deep")
	}
	return m.err == nil
}

// ----------------------------------------------------------------------------------------- lookup

// any reports whether an object anywhere inside value satisfies match.
func (m *measurer) any(value any, match func(object) bool, depth int) bool {
	if !m.descend(depth) {
		return false
	}
	switch v := value.(type) {
	case []any:
		return slices.ContainsFunc(v, func(item any) bool { return m.any(item, match, depth+1) })
	case object:
		if match(v) {
			return true
		}
		for _, item := range v {
			if m.any(item, match, depth+1) {
				return true
			}
		}
	}
	return false
}

func hasType(types ...string) func(object) bool {
	return func(item object) bool {
		kind, _ := item["type"].(string)
		return slices.Contains(types, kind)
	}
}

func hasField(names ...string) func(object) bool {
	return func(item object) bool { return first(item, names...) != nil }
}

func first(from object, names ...string) any {
	for _, name := range names {
		if from[name] != nil {
			return from[name]
		}
	}
	return nil
}

// given reports whether a field is set to something: not null, false or empty.
func given(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case []any:
		return len(v) > 0
	case object:
		return len(v) > 0
	}
	return true
}

func count(set bool) int64 {
	if set {
		return 1
	}
	return 0
}

// list returns a list field. A plain string counts as a list of one.
func (m *measurer) list(from object, name string) []any {
	switch v := from[name].(type) {
	case nil:
		return nil
	case string:
		return []any{v}
	case []any:
		return v
	default:
		m.fail("%s must be a list", name)
		return nil
	}
}

func (m *measurer) integer(from object, limit int64, names ...string) *int64 {
	for _, name := range names {
		if from[name] == nil {
			continue
		}
		number, _ := from[name].(json.Number)
		value, err := strconv.ParseInt(number.String(), 10, 64)
		if err != nil || value < 0 || value > limit {
			m.fail("%s must be an integer in [0, %d]", name, limit)
			return nil
		}
		return &value
	}
	return nil
}

func (m *measurer) choices(from object, names ...string) {
	if number := m.integer(from, maxChoices, names...); number != nil {
		m.Choices = max(1, *number)
	}
}

// tools counts the definitions. They are read as JSON.
func (m *measurer) tools(definitions []any) {
	m.Tools = int64(len(definitions))
	if len(definitions) > 0 {
		m.json(definitions)
	}
}

// foreign reports tools that the caller does not execute. Every other kind runs at the provider,
// which bills for calls and results of its own; an unknown kind must not pass as free.
func foreign(tools []any, own ...any) bool {
	return slices.ContainsFunc(tools, func(tool any) bool {
		definition, isObject := tool.(object)
		return isObject && !slices.Contains(own, definition["type"])
	})
}
