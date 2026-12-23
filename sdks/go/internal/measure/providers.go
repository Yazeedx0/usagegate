package measure

import (
	"encoding/json"
	"slices"
	"strconv"
	"strings"

	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

// cacheRetentions are the prompt-cache retentions with a price class.
var cacheRetentions = []string{"5m", "30m", "1h", "12h"}

var openAIMedia = hasType("image_url", "input_audio", "file", "input_image", "input_file", "computer_screenshot")

func (m *measurer) openAICache() {
	m.Protocol = usage.OpenAI
	options, _ := m.request["prompt_cache_options"].(object)
	retention, _ := options["ttl"].(string)
	if slices.Contains(cacheRetentions, retention) {
		m.CacheWrites = []string{retention}
	} else {
		m.unsupported(cachePricing, options["ttl"] != nil)
	}
}

func (m *measurer) openAIChat() {
	m.openAICache()
	messages := m.list(m.request, "messages")
	modalities, _ := m.request["modalities"].([]any)
	m.unsupported(multimodalInput, m.any(messages, openAIMedia, 0))
	m.unsupported(serverTools, m.request["web_search_options"] != nil)
	m.unsupported(audioOutput, slices.ContainsFunc(modalities, func(kind any) bool { text, _ := kind.(string); return text == "audio" }))
	m.unsupported(predictedOutput, m.request["prediction"] != nil)
	m.Messages = int64(len(messages))
	m.text(messages, 0)
	m.tools(slices.Concat(m.list(m.request, "tools"), m.list(m.request, "functions")))
	m.json(m.request["response_format"])
	m.OutputCap = m.integer(m.request, maxSize, "max_completion_tokens", "max_tokens")
	m.choices(m.request, "n")
}

func (m *measurer) openAIResponses() {
	m.openAICache()
	items, tools := m.list(m.request, "input"), m.list(m.request, "tools")
	hidden := hasType("reasoning", "item_reference", "compaction")
	m.unsupported(serverContext, hasField("previous_response_id", "conversation", "prompt")(m.request))
	m.unsupported(multimodalInput, m.any(items, openAIMedia, 0))
	m.unsupported(reasoningReplay, slices.ContainsFunc(items, func(item any) bool { fields, _ := item.(object); return hidden(fields) }))
	m.unsupported(serverTools, foreign(tools, "function", "custom"))
	m.Messages = int64(len(items)) + count(given(m.request["instructions"]))
	m.text(items, 0)
	m.text(m.request["instructions"], 0)
	m.tools(tools)
	m.json(m.request["text"])
	m.OutputCap = m.integer(m.request, maxSize, "max_output_tokens")
}

func (m *measurer) openAIEmbeddings() {
	m.Protocol = usage.OpenAI
	inputs, isList := m.request["input"].([]any)
	if !isList {
		inputs = []any{m.request["input"]}
	}
	isID := func(token any) bool {
		number, _ := token.(json.Number)
		_, err := strconv.ParseInt(number.String(), 10, 64)
		return err == nil
	}
	for _, input := range inputs {
		text, isText := input.(string)
		tokens, isTokens := input.([]any)
		switch {
		case isText:
			m.TextBytes += int64(len(text))
			m.Messages++
		case isID(input):
			m.TokenIDs++
		case isTokens && !slices.ContainsFunc(tokens, func(token any) bool { return !isID(token) }):
			m.TokenIDs += int64(len(tokens))
		default:
			m.fail("embedding input must be strings or token-id arrays")
		}
	}
	m.OutputCap, m.ReasoningDisabled = new(int64), true
}

var anthropicMedia = hasType("image", "document", "redacted_thinking", "container_upload")

func (m *measurer) anthropicMessages() {
	m.Protocol = usage.Anthropic
	messages, tools := m.list(m.request, "messages"), m.list(m.request, "tools")
	system, compaction := m.request["system"], m.request["compaction"]
	m.unsupported(multimodalInput, m.any(messages, anthropicMedia, 0) || m.any(m.list(m.request, "system"), anthropicMedia, 0))
	m.unsupported(serverTools, foreign(tools, nil, "custom") || given(m.request["mcp_servers"]) || m.request["container"] != nil)
	// A summary is written by a model call of its own, with a prompt that the API adds. A fallback
	// is another model with prices of its own.
	m.unsupported(serverContext, compaction != nil || given(m.request["fallbacks"]) || m.any(m.request["context_management"], func(edit object) bool {
		kind, _ := edit["type"].(string)
		return strings.HasPrefix(kind, "compact")
	}, 0))
	if m.any(m.request, func(item object) bool { _, marked := item["cache_control"]; return marked }, 0) {
		m.CacheWrites = []string{"5m"}
		if m.any(m.request, func(item object) bool {
			control, _ := item["cache_control"].(object)
			ttl, _ := control["ttl"].(string)
			return ttl == "1h"
		}, 0) {
			m.CacheWrites = append(m.CacheWrites, "1h")
		}
	}
	m.Messages = int64(len(messages)) + count(given(system))
	m.text(messages, 0)
	m.text(system, 0)
	m.tools(tools)
	m.json(m.request["output_config"], m.request["output_format"], compaction)
	m.OutputCap = m.integer(m.request, maxSize, "max_tokens")
}

// geminiConfig returns the settings, which the SDK and the REST API name differently.
func geminiConfig(request object) (config object, valid bool) {
	for _, name := range []string{"config", "generation_config", "generationConfig"} {
		if given(request[name]) {
			config, valid = request[name].(object)
			return config, valid
		}
	}
	return nil, true
}

var geminiMedia = hasField("inline_data", "inlineData", "file_data", "fileData")

func (m *measurer) geminiGenerate() {
	m.Protocol = usage.Google
	config, valid := geminiConfig(m.request)
	if !valid {
		m.fail("config must be an object")
	}
	// The REST API has these beside generationConfig, the SDK inside config.
	setting := func(names ...string) any {
		if value := first(config, names...); value != nil {
			return value
		}
		return first(m.request, names...)
	}
	contents, tools := m.list(m.request, "contents"), m.list(config, "tools")
	if len(tools) == 0 {
		tools = m.list(m.request, "tools")
	}
	m.unsupported(multimodalInput, m.any(contents, geminiMedia, 0))
	m.unsupported(cacheStorage, given(setting("cached_content", "cachedContent")))
	m.unsupported(serverContext, setting("continuation_token", "continuationToken") != nil)
	modalities := object{"response_modalities": first(config, "response_modalities", "responseModalities")}
	m.unsupported(audioOutput, slices.ContainsFunc(m.list(modalities, "response_modalities"), func(kind any) bool {
		name, _ := kind.(string)
		return !strings.EqualFold(name, "TEXT") // audio and images do not have the price of text
	}))
	system := setting("system_instruction", "systemInstruction")
	m.Messages = int64(len(contents)) + count(given(system))
	m.text(contents, 0)
	m.text(system, 0)
	m.tools(tools)
	m.Tools = 0
	for _, tool := range tools {
		definition, _ := tool.(object)
		// One entry can define many functions, and each needs its own framing.
		functions := len(m.list(definition, "function_declarations")) + len(m.list(definition, "functionDeclarations"))
		m.Tools += int64(max(1, functions))
		for name := range definition {
			m.unsupported(serverTools, name != "function_declarations" && name != "functionDeclarations")
		}
	}
	m.json(first(config, "response_schema", "responseSchema"), first(config, "response_json_schema", "responseJsonSchema"))
	thinking, _ := first(config, "thinking_config", "thinkingConfig").(object)
	budget, _ := first(thinking, "thinking_budget", "thinkingBudget").(json.Number)
	m.ReasoningDisabled = budget == "0"
	m.OutputCap = m.integer(config, maxSize, "max_output_tokens", "maxOutputTokens")
	m.choices(config, "candidate_count", "candidateCount")
}
