package io.github.yazeedx0.usagegate.usage;

import java.util.HashSet;
import java.util.List;
import java.util.Set;

/**
 * Reads the usage that a provider reports, and names providers, APIs and billable dimensions.
 *
 * <p>Unknown usage stays distinguishable from confirmed zero usage: a response without usage yields
 * a report without counters, never zeros.
 */
public final class Usage {
    /** The provider name of OpenAI. */
    public static final String OPENAI = "openai";
    /** The provider name of Anthropic. */
    public static final String ANTHROPIC = "anthropic";
    /** The provider name of Google Gemini. */
    public static final String GOOGLE = "google";

    /** The API name of OpenAI Chat Completions. */
    public static final String CHAT_COMPLETIONS = "chat.completions";
    /** The API name of OpenAI Responses. */
    public static final String RESPONSES = "responses";
    /** The API name of OpenAI Embeddings. */
    public static final String EMBEDDINGS = "embeddings";
    /** The API name of Anthropic Messages. */
    public static final String MESSAGES = "messages";
    /** The API name of Gemini generate_content. */
    public static final String GENERATE_CONTENT = "generate_content";

    private static final Set<String> DIMENSIONS = allDimensions();

    private Usage() {}

    private static Set<String> allDimensions() {
        Set<String> known = new HashSet<>(Set.of(
                "input.cache_write.text",
                "input.cache_write_5m.text",
                "input.cache_write_30m.text",
                "input.cache_write_1h.text",
                "input.cache_write_12h.text",
                "output.reasoning",
                "tool.web_search.calls",
                "tool.web_fetch.calls",
                "tool.file_search.calls",
                "tool.code_interpreter.sessions",
                "tool.image_generation.calls",
                "storage.cache.token_hours"));
        for (String modality : List.of("text", "audio", "image", "video")) {
            for (String prefix : List.of("input.", "input.cache_read.", "input.tool.", "output.")) {
                known.add(prefix + modality);
            }
        }
        return Set.copyOf(known);
    }

    /**
     * Reports whether a name is a billable dimension of the UsageGate contract.
     *
     * @param name the name, such as {@code input.text}
     * @return true if it is known
     */
    public static boolean isKnownDimension(String name) {
        return DIMENSIONS.contains(name);
    }

    /**
     * Reads the usage of a complete, non-streamed JSON response. A body that cannot be read yields a
     * report without counters, because the provider may have billed the call all the same.
     *
     * @param provider the provider that is paid
     * @param api the API whose response schema applies
     * @param body the response body
     * @return what the provider reported
     * @throws IllegalArgumentException if there is no adapter for the API
     */
    public static UsageReport fromResponse(String provider, String api, byte[] body) {
        return Collector.of(provider, api).respond(body);
    }

    /**
     * Returns an accumulator for the streaming variant of an API.
     *
     * @param provider the provider that is paid
     * @param api the API whose event schema applies
     * @return a new accumulator
     * @throws IllegalArgumentException if there is no adapter for the API
     */
    public static UsageStream stream(String provider, String api) {
        return new UsageStream(Collector.of(provider, api));
    }
}
