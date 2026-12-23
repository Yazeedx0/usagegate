package io.github.yazeedx0.usagegate.pricing;

import io.github.yazeedx0.usagegate.internal.Texts;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import org.jspecify.annotations.Nullable;

/**
 * What the UsageGate server learns about a request before it is sent: sizes and price-relevant
 * parameters, never content. The server computes the bound from it.
 *
 * @param provider the provider name
 * @param api the API name
 * @param model the model name in the request
 * @param protocol the provider whose request schema the request follows
 * @param textBytes the UTF-8 bytes of the text that the model reads
 * @param messages the number of messages
 * @param tools the number of tool definitions
 * @param tokenIds the input that was given as token ids
 * @param outputCap the limit for output tokens, or null if the request has none
 * @param choices the number of answers
 * @param reasoningDisabled whether the model cannot reason
 * @param cacheWrites the prompt cache retentions that the request asks for
 * @param requested the price-relevant request parameters, such as {@code service_tier}
 * @param unsupported what the request uses that no bound covers
 */
public record Measurement(
        String provider,
        String api,
        String model,
        String protocol,
        long textBytes,
        long messages,
        long tools,
        long tokenIds,
        @Nullable Long outputCap,
        long choices,
        boolean reasoningDisabled,
        List<String> cacheWrites,
        Map<String, String> requested,
        List<String> unsupported) {
    private static final long MAX_SIZE = 1_000_000_000_000L;
    private static final long MAX_CHOICES = 1_000_000;
    private static final List<String> RETENTIONS = List.of("5m", "30m", "1h", "12h");
    private static final Set<String> REQUESTED = Set.of("service_tier", "speed", "inference_geo");

    /**
     * Copies the collections and checks the limits of the UsageGate contract.
     *
     * @throws UnboundedRequestException if a value is outside them
     */
    public Measurement {
        require("the provider", Texts.isValid(provider, Texts.MAX_NAME));
        require("the API", Texts.isValid(api, Texts.MAX_NAME));
        require("the model", Texts.isValid(model, Texts.MAX_NAME));
        require("the protocol", Texts.isValid(protocol, Texts.MAX_NAME));
        for (long size : new long[] {textBytes, messages, tools, tokenIds, outputCap == null ? 0 : outputCap}) {
            require("a size", size >= 0 && size <= MAX_SIZE);
        }
        require("the number of choices", choices >= 1 && choices <= MAX_CHOICES);
        List<String> asked = List.copyOf(cacheWrites);
        require("a cache retention", RETENTIONS.containsAll(asked));
        cacheWrites = RETENTIONS.stream().filter(asked::contains).toList();
        requested = Map.copyOf(requested);
        require("a price-relevant parameter", isRequestable(requested));
        unsupported = List.copyOf(new TreeSet<>(unsupported));
    }

    private static void require(String what, boolean valid) {
        if (!valid) {
            throw new UnboundedRequestException(List.of(what + " of the request is outside its limits"));
        }
    }

    /**
     * Reports whether the server accepts these request parameters: {@code service_tier}, {@code
     * speed} and {@code inference_geo}, with short identifiers as values.
     *
     * @param attributes names and values
     * @return true if it does
     */
    public static boolean isRequestable(Map<String, String> attributes) {
        return REQUESTED.containsAll(attributes.keySet())
                && attributes.values().stream().allMatch(Texts::isToken);
    }

    /**
     * Replaces the price-relevant request parameters.
     *
     * @param attributes the parameters
     * @return a new measurement
     */
    public Measurement withRequested(Map<String, String> attributes) {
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
                attributes,
                unsupported);
    }
}
