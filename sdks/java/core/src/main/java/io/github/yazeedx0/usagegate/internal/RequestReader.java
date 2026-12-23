package io.github.yazeedx0.usagegate.internal;

import io.github.yazeedx0.usagegate.pricing.Measurement;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.OptionalLong;
import java.util.Set;
import java.util.function.Predicate;
import java.util.stream.Stream;
import org.jspecify.annotations.Nullable;

/**
 * Measures a request where it is made. The content is read here and goes no further: only the sizes
 * and price-relevant parameters of a {@link Measurement} leave this class.
 */
public final class RequestReader {
    private static final int MAX_DEPTH = 64;

    // Names of the UsageGate contract for what no bound covers.
    private static final String MULTIMODAL_INPUT = "multimodal_input";
    private static final String SERVER_TOOLS = "server_tools";
    private static final String SERVER_CONTEXT = "server_context";
    private static final String AUDIO_OUTPUT = "audio_output";
    private static final String PREDICTED_OUTPUT = "predicted_output";
    private static final String REASONING_REPLAY = "reasoning_replay";
    private static final String CACHE_PRICING = "cache_pricing";
    private static final String CACHE_STORAGE = "cache_storage";

    // Fields that hold tool arguments or results as JSON of the caller's own shape: Anthropic
    // tool_use.input, Gemini functionCall.args and functionResponse.response, OpenAI-compatible
    // arguments and output given as objects.
    private static final Set<String> JSON_FIELDS = Set.of("input", "args", "response", "arguments", "output");
    private static final Set<String> OPENAI_MEDIA =
            Set.of("image_url", "input_audio", "file", "input_image", "input_file", "computer_screenshot");
    private static final Set<String> OPENAI_HIDDEN_ITEMS = Set.of("reasoning", "item_reference", "compaction");
    private static final Set<String> OPENAI_RETENTIONS = Set.of("5m", "30m", "1h", "12h");
    private static final Set<String> ANTHROPIC_MEDIA =
            Set.of("image", "document", "redacted_thinking", "container_upload");
    private static final String[] GEMINI_MEDIA = {"inline_data", "inlineData", "file_data", "fileData"};
    private static final Set<String> GEMINI_FUNCTIONS = Set.of("function_declarations", "functionDeclarations");

    private final String provider;
    private final String api;
    private final Map<String, @Nullable Object> request;
    private final List<String> unsupported = new ArrayList<>();

    private RequestReader(String provider, String api, Map<String, @Nullable Object> request) {
        this.provider = provider;
        this.api = api;
        this.request = request;
    }

    /**
     * Measures the JSON body of a request. The API decides the schema: a compatible provider is
     * measured like the one that defined it.
     *
     * @throws UnboundedRequestException if the request cannot be measured
     */
    public static Measurement measure(String provider, String api, byte[] body) {
        try {
            return measure(provider, api, Json.parseObject(body));
        } catch (JsonException e) {
            throw unbounded("the request body is not a JSON object: " + e.getMessage());
        }
    }

    public static Measurement measure(String provider, String api, Map<String, @Nullable Object> request) {
        RequestReader reader = new RequestReader(provider, api, request);
        return switch (api) {
            case Usage.CHAT_COMPLETIONS -> reader.openAiChat();
            case Usage.RESPONSES -> reader.openAiResponses();
            case Usage.EMBEDDINGS -> reader.openAiEmbeddings();
            case Usage.MESSAGES -> reader.anthropicMessages();
            case Usage.GENERATE_CONTENT -> reader.geminiGenerate();
            default -> throw unbounded("there is no way to measure a request to " + provider + "/" + api);
        };
    }

    /**
     * Reads the price-relevant parameters alone, for a request whose bound the caller states. A value
     * that is not an identifier becomes a marker that no price matches.
     */
    public static Map<String, String> requested(String api, Map<String, @Nullable Object> request) {
        Map<String, String> found = new HashMap<>();
        parameters(api, request).forEach((name, value) -> {
            String label = Texts.label(value);
            if (label != null) {
                found.put(name, label);
            }
        });
        return found;
    }

    private static Map<String, Object> parameters(String api, Map<String, @Nullable Object> request) {
        Map<String, Object> found = new HashMap<>();
        if (api.equals(Usage.GENERATE_CONTENT)) {
            Object tier = first(geminiConfig(request), "service_tier", "serviceTier");
            if (tier == null) {
                tier = first(request, "service_tier", "serviceTier");
            }
            if (tier != null) {
                found.put("service_tier", tier);
            }
        } else if (!api.equals(Usage.EMBEDDINGS)) {
            List<String> names = api.equals(Usage.MESSAGES)
                    ? List.of("service_tier", "speed", "inference_geo")
                    : List.of("service_tier");
            for (String name : names) {
                Object value = request.get(name);
                if (value != null) {
                    found.put(name, value);
                }
            }
        }
        return found;
    }

    private static UnboundedRequestException unbounded(String reason) {
        return new UnboundedRequestException(List.of(reason));
    }

    private Measurement measurement(
            String protocol,
            long textBytes,
            long messages,
            long tools,
            long tokenIds,
            @Nullable Long outputCap,
            long choices,
            boolean reasoningDisabled,
            List<String> cacheWrites) {
        if (!(request.get("model") instanceof String model) || model.isEmpty()) {
            throw unbounded("the request has no model");
        }
        Map<String, String> requested = new HashMap<>();
        parameters(api, request).forEach((name, value) -> {
            if (!(value instanceof String text) || !Texts.isToken(text)) {
                throw unbounded(name + " must be a short identifier");
            }
            requested.put(name, text);
        });
        return new Measurement(
                provider,
                api,
                model,
                protocol,
                textBytes,
                messages,
                tools,
                tokenIds,
                outputCap,
                choices,
                reasoningDisabled,
                cacheWrites,
                requested,
                unsupported);
    }

    private Measurement openAiChat() {
        List<@Nullable Object> messages = list(request, "messages");
        List<@Nullable Object> tools = new ArrayList<>(list(request, "tools"));
        tools.addAll(list(request, "functions"));
        if (contains(messages, hasType(OPENAI_MEDIA))) {
            unsupported.add(MULTIMODAL_INPUT);
        }
        if (request.get("web_search_options") != null) {
            unsupported.add(SERVER_TOOLS);
        }
        if (request.get("modalities") instanceof List<?> modalities && modalities.contains("audio")) {
            unsupported.add(AUDIO_OUTPUT);
        }
        if (request.get("prediction") != null) {
            unsupported.add(PREDICTED_OUTPUT);
        }
        return measurement(
                Usage.OPENAI,
                text(messages) + definitions(tools) + json(request.get("response_format")),
                messages.size(),
                tools.size(),
                0,
                integer(request, "max_completion_tokens", "max_tokens"),
                atLeastOne(integer(request, "n")),
                false,
                openAiCacheWrites());
    }

    private Measurement openAiResponses() {
        List<@Nullable Object> items = list(request, "input");
        List<@Nullable Object> tools = list(request, "tools");
        if (first(request, "previous_response_id", "conversation", "prompt") != null) {
            unsupported.add(SERVER_CONTEXT);
        }
        if (contains(items, hasType(OPENAI_MEDIA))) {
            unsupported.add(MULTIMODAL_INPUT);
        }
        if (objects(items).anyMatch(hasType(OPENAI_HIDDEN_ITEMS))) {
            unsupported.add(REASONING_REPLAY);
        }
        // Tools of any other type run at the provider, which bills for calls and results of its own.
        if (!objects(tools).allMatch(hasType(Set.of("function", "custom")))) {
            unsupported.add(SERVER_TOOLS);
        }
        Object instructions = request.get("instructions");
        return measurement(
                Usage.OPENAI,
                text(items) + text(instructions) + definitions(tools) + json(request.get("text")),
                items.size() + (isPresent(instructions) ? 1 : 0),
                tools.size(),
                0,
                integer(request, "max_output_tokens"),
                1,
                false,
                openAiCacheWrites());
    }

    private List<String> openAiCacheWrites() {
        Object ttl = first(Json.object(request.get("prompt_cache_options")), "ttl");
        if (ttl == null) {
            return List.of();
        }
        if (ttl instanceof String retention && OPENAI_RETENTIONS.contains(retention)) {
            return List.of(retention);
        }
        unsupported.add(CACHE_PRICING);
        return List.of();
    }

    private Measurement openAiEmbeddings() {
        Object input = request.get("input");
        List<@Nullable Object> inputs = Json.list(input);
        long textBytes = 0;
        long texts = 0;
        long tokenIds = 0;
        for (Object item : inputs == null ? Collections.singletonList(input) : inputs) {
            List<@Nullable Object> ids = Json.list(item);
            if (item instanceof String text) {
                textBytes += bytes(text);
                texts++;
            } else if (isInteger(item)) {
                tokenIds++;
            } else if (ids != null && ids.stream().allMatch(RequestReader::isInteger)) {
                tokenIds += ids.size();
            } else {
                throw unbounded("embedding input must be strings or token-id arrays");
            }
        }
        return measurement(Usage.OPENAI, textBytes, texts, 0, tokenIds, 0L, 1, true, List.of());
    }

    private static boolean isInteger(@Nullable Object value) {
        return value instanceof JsonNumber number && number.toLong().isPresent();
    }

    private Measurement anthropicMessages() {
        List<@Nullable Object> messages = list(request, "messages");
        List<@Nullable Object> tools = list(request, "tools");
        Object system = request.get("system");
        if (contains(messages, hasType(ANTHROPIC_MEDIA))
                || contains(list(request, "system"), hasType(ANTHROPIC_MEDIA))) {
            unsupported.add(MULTIMODAL_INPUT);
        }
        if (!objects(tools).allMatch(tool -> tool.get("type") == null || "custom".equals(tool.get("type")))
                || isPresent(request.get("mcp_servers"))
                || request.get("container") != null) {
            unsupported.add(SERVER_TOOLS);
        }
        // A summary is written by a model call of its own, with a prompt that the API adds. A fallback
        // answers at the prices of another model.
        Object summary = request.get("compaction");
        if (summary != null
                || isPresent(request.get("fallbacks"))
                || contains(
                        request.get("context_management"),
                        edit -> edit.get("type") instanceof String type && type.startsWith("compact"))) {
            unsupported.add(SERVER_CONTEXT);
        }
        List<String> cacheWrites = new ArrayList<>();
        if (contains(request, object -> object.containsKey("cache_control"))) {
            cacheWrites.add("5m");
            if (contains(request, object -> "1h".equals(first(Json.object(object.get("cache_control")), "ttl")))) {
                cacheWrites.add("1h");
            }
        }
        return measurement(
                Usage.ANTHROPIC,
                text(messages)
                        + text(system)
                        + definitions(tools)
                        + json(request.get("output_config"))
                        + json(request.get("output_format"))
                        + json(summary),
                messages.size() + (isPresent(system) ? 1 : 0),
                tools.size(),
                0,
                integer(request, "max_tokens"),
                1,
                false,
                cacheWrites);
    }

    private static @Nullable Map<String, @Nullable Object> geminiConfig(Map<String, @Nullable Object> request) {
        Object config = present(request, "config", "generation_config", "generationConfig");
        return config == null ? Map.of() : Json.object(config);
    }

    private Measurement geminiGenerate() {
        Map<String, @Nullable Object> config = geminiConfig(request);
        if (config == null) {
            throw unbounded("config must be an object");
        }
        List<@Nullable Object> contents = list(request, "contents");
        List<@Nullable Object> tools = list(config, "tools");
        if (tools.isEmpty()) {
            tools = list(request, "tools");
        }
        if (contains(contents, object -> first(object, GEMINI_MEDIA) != null)) {
            unsupported.add(MULTIMODAL_INPUT);
        }
        if (!objects(tools).allMatch(tool -> GEMINI_FUNCTIONS.containsAll(tool.keySet()))) {
            unsupported.add(SERVER_TOOLS);
        }
        if (geminiSetting(config, "cached_content", "cachedContent") != null) {
            unsupported.add(CACHE_STORAGE);
        }
        if (first(config, "continuation_token", "continuationToken") != null
                || first(request, "continuation_token", "continuationToken") != null) {
            unsupported.add(SERVER_CONTEXT);
        }
        // Audio and images do not have the price of text.
        if (!list(config, "response_modalities", "responseModalities").stream()
                .allMatch(modality -> modality instanceof String name && name.equalsIgnoreCase("TEXT"))) {
            unsupported.add(AUDIO_OUTPUT);
        }
        // One entry can define many functions, and each needs its own framing.
        long functions = 0;
        for (Object tool : tools) {
            long declared = 0;
            for (String name : GEMINI_FUNCTIONS) {
                declared += list(Json.object(tool), name).size();
            }
            functions += Math.max(1, declared);
        }
        Object budget = first(
                Json.object(present(config, "thinking_config", "thinkingConfig")), "thinking_budget", "thinkingBudget");
        Object system = geminiSetting(config, "system_instruction", "systemInstruction");
        return measurement(
                Usage.GOOGLE,
                text(contents)
                        + text(system)
                        + definitions(tools)
                        + json(first(config, "response_schema", "responseSchema"))
                        + json(first(config, "response_json_schema", "responseJsonSchema")),
                contents.size() + (system == null ? 0 : 1),
                functions,
                0,
                integer(config, "max_output_tokens", "maxOutputTokens"),
                atLeastOne(integer(config, "candidate_count", "candidateCount")),
                budget instanceof JsonNumber number && number.toLong().equals(OptionalLong.of(0)),
                List.of());
    }

    /** The SDK of Google puts these fields into the configuration, its REST API beside it. */
    private @Nullable Object geminiSetting(Map<String, @Nullable Object> config, String... names) {
        Object value = present(config, names);
        return value == null ? present(request, names) : value;
    }

    // ------------------------------------------------------------------------------------- sizes

    private static long bytes(String text) {
        return text.getBytes(StandardCharsets.UTF_8).length;
    }

    /**
     * Measures messages: the UTF-8 bytes of every string, number and boolean. Their own field names
     * are framing. No tokenizer produces more tokens than bytes, which is what makes this a bound.
     */
    private static long text(@Nullable Object value) {
        return leaves(value, 0);
    }

    private static long leaves(@Nullable Object value, int depth) {
        requireDepth(depth);
        if (value instanceof String text) {
            return bytes(text);
        }
        if (value instanceof JsonNumber number) {
            return number.text().length();
        }
        if (value instanceof Boolean flag) {
            return flag.toString().length();
        }
        long total = 0;
        List<@Nullable Object> list = Json.list(value);
        Map<String, @Nullable Object> object = Json.object(value);
        if (list != null) {
            for (Object item : list) {
                total += leaves(item, depth + 1);
            }
        } else if (object != null) {
            for (Map.Entry<String, @Nullable Object> entry : object.entrySet()) {
                Object item = entry.getValue();
                boolean isJson = JSON_FIELDS.contains(entry.getKey()) && (item instanceof Map || item instanceof List);
                total += isJson ? json(item) : leaves(item, depth + 1);
            }
        }
        return total;
    }

    /**
     * Measures schemas and arguments as compact JSON: names and punctuation are part of what the
     * model reads.
     */
    private static long json(@Nullable Object value) {
        if (value == null) {
            return 0;
        }
        contains(value, object -> false); // refuses nesting that is too deep
        return bytes(Json.compact(value));
    }

    private static long definitions(List<@Nullable Object> tools) {
        return tools.isEmpty() ? 0 : json(tools);
    }

    // ------------------------------------------------------------------------------------ fields

    private static void requireDepth(int depth) {
        if (depth > MAX_DEPTH) {
            throw unbounded("request nesting too deep");
        }
    }

    /** Reports whether an object anywhere inside the value matches. */
    private static boolean contains(@Nullable Object value, Predicate<Map<String, @Nullable Object>> matches) {
        return contains(value, matches, 0);
    }

    private static boolean contains(
            @Nullable Object value, Predicate<Map<String, @Nullable Object>> matches, int depth) {
        requireDepth(depth);
        List<@Nullable Object> list = Json.list(value);
        Map<String, @Nullable Object> object = Json.object(value);
        if (object != null && matches.test(object)) {
            return true;
        }
        Collection<@Nullable Object> children = list != null ? list : object != null ? object.values() : List.of();
        for (Object child : children) {
            if (contains(child, matches, depth + 1)) {
                return true;
            }
        }
        return false;
    }

    /** Returns the items that are objects. */
    private static Stream<Map<String, @Nullable Object>> objects(List<@Nullable Object> items) {
        List<Map<String, @Nullable Object>> objects = new ArrayList<>();
        for (Object item : items) {
            Map<String, @Nullable Object> object = Json.object(item);
            if (object != null) {
                objects.add(object);
            }
        }
        return objects.stream();
    }

    private static Predicate<Map<String, @Nullable Object>> hasType(Set<String> wanted) {
        return object -> object.get("type") instanceof String type && wanted.contains(type);
    }

    private static @Nullable Object first(@Nullable Map<String, @Nullable Object> from, String... names) {
        if (from != null) {
            for (String name : names) {
                if (from.get(name) != null) {
                    return from.get(name);
                }
            }
        }
        return null;
    }

    /** As {@link #first}, but an empty value does not hide the other spelling of a field. */
    private static @Nullable Object present(Map<String, @Nullable Object> from, String... names) {
        for (String name : names) {
            if (isPresent(from.get(name))) {
                return from.get(name);
            }
        }
        return null;
    }

    /** Returns a list field; a plain string counts as a list of one. */
    private static List<@Nullable Object> list(@Nullable Map<String, @Nullable Object> from, String... names) {
        Object value = first(from, names);
        if (value == null) {
            return List.of();
        }
        if (value instanceof String) {
            return Collections.singletonList(value);
        }
        List<@Nullable Object> list = Json.list(value);
        if (list == null) {
            throw unbounded(names[0] + " must be a list");
        }
        return list;
    }

    private static @Nullable Long integer(Map<String, @Nullable Object> from, String... names) {
        Object value = first(from, names);
        if (value == null) {
            return null;
        }
        OptionalLong count = value instanceof JsonNumber number ? number.toLong() : OptionalLong.empty();
        if (count.isEmpty() || count.getAsLong() < 0) {
            throw unbounded(names[0] + " must be a non-negative integer");
        }
        return count.getAsLong();
    }

    private static long atLeastOne(@Nullable Long count) {
        return count == null ? 1 : Math.max(1, count);
    }

    private static boolean isPresent(@Nullable Object value) {
        return value != null
                && !"".equals(value)
                && !(value instanceof List<?> list && list.isEmpty())
                && !(value instanceof Map<?, ?> map && map.isEmpty());
    }
}
