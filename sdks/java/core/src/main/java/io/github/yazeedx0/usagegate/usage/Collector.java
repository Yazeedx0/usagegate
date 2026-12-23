package io.github.yazeedx0.usagegate.usage;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonException;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import io.github.yazeedx0.usagegate.internal.Texts;
import io.github.yazeedx0.usagegate.usage.Projection.UnreadableException;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.OptionalLong;
import java.util.Set;
import org.jspecify.annotations.Nullable;

/**
 * Knows where an API puts its usage, in a response or in the events of a stream. It does not know
 * what the counters mean: that is the server's part. It keeps counters only, never content.
 */
abstract sealed class Collector {
    private static final int MAX_COUNT = 1_000_000;
    private static final int MAX_ITEM_TYPES = 32;

    final String provider;

    @Nullable
    String model;

    @Nullable
    Map<String, @Nullable Object> usage;

    @Nullable
    String serviceTier;

    @Nullable
    String status;

    Map<String, Integer> items = Map.of();
    int unreadable;
    boolean errored;
    boolean ended;
    boolean totals;

    private Collector(String provider) {
        this.provider = provider;
    }

    static Collector of(String provider, String api) {
        return switch (api) {
            case Usage.CHAT_COMPLETIONS -> new Chat(provider);
            case Usage.RESPONSES -> new Responses(provider);
            case Usage.EMBEDDINGS -> new Embeddings(provider);
            case Usage.MESSAGES -> new Messages(provider);
            case Usage.GENERATE_CONTENT -> new GenerateContent(provider);
            default -> throw new IllegalArgumentException("no usage adapter for " + provider + "/" + api);
        };
    }

    abstract String protocol();

    abstract String api();

    /** Reads an answer that was not streamed. */
    abstract void read(Map<String, @Nullable Object> response);

    /** Reads one event of a stream. */
    abstract void consume(Map<String, @Nullable Object> event);

    final UsageReport respond(byte[] body) {
        Map<String, @Nullable Object> response = object(body);
        if (response != null) {
            read(response);
        }
        return new UsageReport(this, null);
    }

    final void feed(byte[] event) {
        Map<String, @Nullable Object> fields = object(event);
        if (fields != null) {
            consume(fields);
        }
    }

    final UsageReport end(boolean interrupted) {
        return new UsageReport(this, new UsageReport.StreamEnd(interrupted, errored, ended, totals));
    }

    /** Unexpected data is counted, never thrown: accounting must not break the caller's stream. */
    final void drop() {
        unreadable = Math.min(unreadable + 1, MAX_COUNT);
    }

    private @Nullable Map<String, @Nullable Object> object(byte[] json) {
        Map<String, @Nullable Object> object = null;
        try {
            object = Json.object(Json.parse(json));
        } catch (JsonException e) {
            // Counted below, like any other value that is not an object.
        }
        if (object == null) {
            drop();
        }
        return object;
    }

    final void nameModel(@Nullable Map<String, @Nullable Object> source, String... names) {
        if (model == null && first(source, names) instanceof String name) {
            String clipped = Texts.clip(name);
            model = clipped.isEmpty() ? null : clipped;
        }
    }

    /** A usage object is a snapshot of the whole answer, never a delta: a later one replaces it. */
    final boolean snapshot(@Nullable Object reported) {
        if (reported == null) {
            return false;
        }
        try {
            usage = Projection.of(reported);
            return true;
        } catch (UnreadableException e) {
            drop();
            return false;
        }
    }

    private static @Nullable Object first(@Nullable Map<String, @Nullable Object> source, String... names) {
        if (source != null) {
            for (String name : names) {
                if (source.get(name) != null) {
                    return source.get(name);
                }
            }
        }
        return null;
    }

    private static boolean hasText(@Nullable Object source, String... names) {
        return first(Json.object(source), names) instanceof String text && !text.isEmpty();
    }

    private static List<@Nullable Object> list(Map<String, @Nullable Object> source, String name) {
        List<@Nullable Object> list = Json.list(source.get(name));
        return list == null ? List.of() : list;
    }

    private abstract static sealed class OpenAi extends Collector {
        OpenAi(String provider) {
            super(provider);
        }

        @Override
        final String protocol() {
            return Usage.OPENAI;
        }

        @Override
        void read(Map<String, @Nullable Object> response) {
            nameModel(response, "model");
            serviceTier = Texts.label(response.get("service_tier"));
            snapshot(response.get("usage"));
        }
    }

    /**
     * OpenAI sends usage only in one last chunk without choices. Some compatible providers repeat it
     * in every chunk, as a running total. So it covers everything only if it came with or after a
     * finish reason, or in a chunk without choices.
     */
    private static final class Chat extends OpenAi {
        Chat(String provider) {
            super(provider);
        }

        @Override
        String api() {
            return Usage.CHAT_COMPLETIONS;
        }

        @Override
        void consume(Map<String, @Nullable Object> event) {
            nameModel(event, "model");
            if (serviceTier == null) {
                serviceTier = Texts.label(event.get("service_tier"));
            }
            errored |= event.get("error") != null;
            Object reported = event.get("usage");
            List<@Nullable Object> choices = list(event, "choices");
            ended |= choices.stream().anyMatch(choice -> hasText(choice, "finish_reason"))
                    || (reported != null && choices.isEmpty());
            if (snapshot(reported)) {
                totals = ended;
            }
        }
    }

    /**
     * Only the last event of a stream holds a response with usage, also if it failed or is
     * incomplete. Events are numbered; a repeated number is a duplicate.
     */
    private static final class Responses extends OpenAi {
        private static final Set<String> TERMINAL =
                Set.of("response.completed", "response.incomplete", "response.failed");

        private long lastSequence = -1;

        Responses(String provider) {
            super(provider);
        }

        @Override
        String api() {
            return Usage.RESPONSES;
        }

        @Override
        void read(Map<String, @Nullable Object> response) {
            super.read(response);
            status = Texts.label(response.get("status"));
            Map<String, Integer> kinds = new LinkedHashMap<>();
            for (Object item : list(response, "output")) {
                String kind = Texts.label(first(Json.object(item), "type"));
                kinds.merge(kind == null ? Texts.UNRECOGNIZED : kind, 1, (a, b) -> Math.min(a + b, MAX_COUNT));
            }
            Map<String, Integer> most = new LinkedHashMap<>();
            kinds.entrySet().stream()
                    .sorted(Map.Entry.comparingByValue(Collections.reverseOrder()))
                    .limit(MAX_ITEM_TYPES)
                    .forEach(kind -> most.put(kind.getKey(), kind.getValue()));
            items = Collections.unmodifiableMap(most);
        }

        @Override
        void consume(Map<String, @Nullable Object> event) {
            Object number = event.get("sequence_number");
            if (number != null) {
                OptionalLong sequence = number instanceof JsonNumber json ? json.toLong() : OptionalLong.empty();
                if (sequence.isEmpty()) {
                    drop();
                    return;
                }
                if (sequence.getAsLong() <= lastSequence) {
                    return;
                }
                lastSequence = sequence.getAsLong();
            }
            Map<String, @Nullable Object> response = Json.object(event.get("response"));
            nameModel(response, "model");
            if ("error".equals(event.get("type"))) {
                errored = true;
            } else if (event.get("type") instanceof String type && TERMINAL.contains(type)) {
                if (response == null) {
                    drop();
                    return;
                }
                read(response);
                ended = true;
                totals = usage != null;
            }
        }
    }

    private static final class Embeddings extends OpenAi {
        Embeddings(String provider) {
            super(provider);
        }

        @Override
        String api() {
            return Usage.EMBEDDINGS;
        }

        /** There is no stream of this API, so no event of one can be read. */
        @Override
        void consume(Map<String, @Nullable Object> event) {
            drop();
        }
    }

    /**
     * {@code message_start} holds the input and cache counters and a first output count. Every {@code
     * message_delta} holds cumulative counters, so a field replaces its earlier value. Without one,
     * the output counter is only its state at the start.
     */
    private static final class Messages extends Collector {
        private boolean started;

        Messages(String provider) {
            super(provider);
        }

        @Override
        String protocol() {
            return Usage.ANTHROPIC;
        }

        @Override
        String api() {
            return Usage.MESSAGES;
        }

        @Override
        void read(Map<String, @Nullable Object> response) {
            nameModel(response, "model");
            snapshot(response.get("usage"));
        }

        @Override
        void consume(Map<String, @Nullable Object> event) {
            switch (String.valueOf(event.get("type"))) {
                case "message_start" -> {
                    if (!started) {
                        started = true;
                        Map<String, @Nullable Object> message = Json.object(event.get("message"));
                        nameModel(message, "model");
                        merge(first(message, "usage"));
                    }
                }
                case "message_delta" -> totals |= !ended && merge(event.get("usage"));
                case "message_stop" -> ended = true;
                case "error" -> errored = true;
                default -> {
                    // Content.
                }
            }
        }

        private boolean merge(@Nullable Object reported) {
            Map<String, @Nullable Object> before = usage;
            if (!snapshot(reported)) {
                return false;
            }
            if (before == null || usage == null) {
                return true;
            }
            try {
                usage = Projection.merge(before, usage);
                return true;
            } catch (UnreadableException e) {
                usage = before;
                drop();
                return false;
            }
        }
    }

    /**
     * The SDK of Google spells fields in snake_case, its REST API in camelCase. Any chunk of a stream
     * may hold usage, as a snapshot. It covers everything if it came with or after a finish reason.
     */
    private static final class GenerateContent extends Collector {
        GenerateContent(String provider) {
            super(provider);
        }

        @Override
        String protocol() {
            return Usage.GOOGLE;
        }

        @Override
        String api() {
            return Usage.GENERATE_CONTENT;
        }

        @Override
        void read(Map<String, @Nullable Object> response) {
            nameModel(response, "model_version", "modelVersion");
            snapshot(first(response, "usage_metadata", "usageMetadata"));
        }

        @Override
        void consume(Map<String, @Nullable Object> event) {
            nameModel(event, "model_version", "modelVersion");
            ended |= list(event, "candidates").stream()
                    .anyMatch(candidate -> hasText(candidate, "finish_reason", "finishReason"));
            if (snapshot(first(event, "usage_metadata", "usageMetadata"))) {
                totals = ended;
            }
        }
    }
}
