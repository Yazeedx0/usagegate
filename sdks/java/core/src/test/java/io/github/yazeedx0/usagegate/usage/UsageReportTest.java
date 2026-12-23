package io.github.yazeedx0.usagegate.usage;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;

import io.github.yazeedx0.usagegate.internal.Json;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.stream.Collectors;
import java.util.stream.IntStream;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.Test;

/**
 * The limits of a report. The server refuses a whole batch of facts for one report outside them, so
 * no answer of a provider may lead to one.
 */
class UsageReportTest {
    private static byte[] utf8(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }

    private static UsageReport chat(String usage) {
        return Usage.fromResponse(
                Usage.OPENAI, Usage.CHAT_COMPLETIONS, utf8("{\"model\":\"m\",\"usage\":" + usage + "}"));
    }

    private static void expect(String expected, String usage) {
        assertEquals(expected, Json.canonical(chat(usage).counters()), usage);
    }

    /** Returns count members with names of their own. */
    private static String members(String prefix, int count) {
        return IntStream.range(0, count)
                .mapToObj(i -> "\"" + prefix + i + "\":1")
                .collect(Collectors.joining(","));
    }

    @Test
    void numbersStayExact() {
        expect("{\"a\":9007199254740993}", "{\"a\":9007199254740993}");
        expect("{\"a\":9223372036854775807}", "{\"a\":9223372036854775807}");
        expect("{\"a\":-9223372036854775807}", "{\"a\":-9223372036854775807}");
        expect("{\"a\":\"-9223372036854775808\"}", "{\"a\":-9223372036854775808}");
        expect("{\"a\":\"9223372036854775808\"}", "{\"a\":9223372036854775808}");
        expect("{\"a\":0}", "{\"a\":-0}");
        expect("{\"a\":\"0.1\"}", "{\"a\":0.1}");
        expect("{\"a\":\"1e3\"}", "{\"a\":1e3}");
        expect("{\"a\":\"\"}", "{\"a\":1" + "0".repeat(64) + "}");
    }

    @Test
    void textInAPriceFieldIsAlwaysAnIdentifier() {
        expect("{\"speed\":\"fast\"}", "{\"speed\":\"fast\"}");
        expect("{\"speed\":\"unrecognized\"}", "{\"speed\":\"two words\"}");
        expect("{\"speed\":\"unrecognized\"}", "{\"speed\":-0.5}");
        expect("{\"speed\":\"unrecognized\"}", "{\"speed\":1e+5}");
        expect("{\"speed\":\"1.5\"}", "{\"speed\":1.5}");
        expect("{\"speed\":[\"unrecognized\",null]}", "{\"speed\":[\"two words\",null]}");
        expect("{\"other\":\"\"}", "{\"other\":\"fast\"}");
    }

    @Test
    void unknownNamesLeaveAMarkIfTheyCouldBeBilled() {
        expect("{\"unrecognized\":1}", "{\"a b\":5}");
        expect("{\"unrecognized\":1}", "{\"a b\":{\"c\":0.5}}");
        expect("{}", "{\"a b\":0,\"c d\":\"text\",\"e f\":null,\"g h\":-1}");
    }

    @Test
    void usageBeyondTheLimitsIsUnreadable() {
        assertNotNull(chat("{" + members("a", 127) + "}").counters());
        for (String usage : List.of(
                "{" + members("a", 128) + "}",
                "{\"a\":{\"b\":{\"c\":{\"d\":{\"e\":1}}}}}",
                "[" + "1,".repeat(130) + "1]",
                "7",
                "\"text\"")) {
            UsageReport report = chat(usage);
            assertNull(report.counters(), usage);
            assertEquals(1, report.unreadable(), usage);
        }
        assertEquals(0, chat("null").unreadable());
        assertNull(chat("null").counters());
    }

    @Test
    void unreadableAnswersAreNotErrors() {
        for (String body : List.of("", "[]", "7", "{\"usage\":", "\uFEFF{}")) {
            UsageReport report = Usage.fromResponse(Usage.OPENAI, Usage.EMBEDDINGS, utf8(body));
            assertNull(report.counters(), body);
            assertEquals(1, report.unreadable(), body);
        }
        assertThrows(IllegalArgumentException.class, () -> Usage.fromResponse(Usage.OPENAI, "batches", utf8("{}")));
    }

    private static UsageStream messages(String startUsage, String deltaUsage) {
        UsageStream stream = Usage.stream(Usage.ANTHROPIC, Usage.MESSAGES);
        stream.feed(utf8("{\"type\":\"message_start\",\"message\":{\"model\":\"c\",\"usage\":" + startUsage + "}}"));
        stream.feed(utf8("{\"type\":\"message_delta\",\"usage\":" + deltaUsage + "}"));
        return stream;
    }

    @Test
    void mergedUsageStaysWithinTheLimits() {
        UsageReport most = messages("{" + members("a", 100) + "}", "{" + members("b", 27) + "}")
                .finish(false);
        Map<String, @Nullable Object> merged = most.counters();
        assertNotNull(merged);
        assertEquals(127, merged.size());
        assertEquals(0, most.unreadable());

        UsageReport over = messages("{" + members("a", 100) + "}", "{" + members("b", 28) + "}")
                .finish(false);
        Map<String, @Nullable Object> kept = over.counters();
        assertNotNull(kept);
        assertEquals(100, kept.size());
        assertEquals(1, over.unreadable());
        assertEquals(new UsageReport.StreamEnd(false, false, false, false), over.stream());
    }

    @Test
    void namesOfModelsAreStorable() {
        for (Map.Entry<String, String> model : Map.of(
                        "a\\u0000b", "ab", "\\ud83d\\ude00".repeat(300), "\ud83d\ude00".repeat(256))
                .entrySet()) {
            byte[] body = utf8("{\"model\":\"" + model.getKey() + "\"}");
            assertEquals(
                    model.getValue(),
                    Usage.fromResponse(Usage.OPENAI, Usage.RESPONSES, body).model());
        }
        byte[] empty = utf8("{\"model\":\"\\u0000\"}");
        assertNull(Usage.fromResponse(Usage.OPENAI, Usage.RESPONSES, empty).model());
    }

    @Test
    void aFinishedStreamDoesNotChange() {
        UsageStream stream = messages("{\"input_tokens\":1}", "{\"output_tokens\":2}");
        UsageReport report = stream.finish(true);
        stream.feed(utf8("{\"type\":\"message_stop\"}"));
        stream.drop();
        assertSame(report, stream.finish(false));
        assertEquals(new UsageReport.StreamEnd(true, false, false, true), report.stream());
        assertEquals(0, report.unreadable());
    }

    @Test
    void onlyTheMostFrequentItemsAreCounted() {
        String items = IntStream.range(0, 40)
                .mapToObj(i -> "{\"type\":\"t" + i + "\"}")
                .collect(Collectors.joining(","));
        UsageReport report = Usage.fromResponse(
                Usage.OPENAI, Usage.RESPONSES, utf8("{\"output\":[" + items + ",{\"type\":\"t39\"},7]}"));
        assertEquals(32, report.items().size());
        assertEquals(2, report.items().get("t39"));
        assertEquals(1, report.items().get("t0"));
    }
}
