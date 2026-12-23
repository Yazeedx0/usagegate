package io.github.yazeedx0.usagegate;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;

import io.github.yazeedx0.usagegate.Fixtures.Case;
import io.github.yazeedx0.usagegate.internal.Fact;
import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.RequestReader;
import io.github.yazeedx0.usagegate.money.Money;
import io.github.yazeedx0.usagegate.pricing.Measurement;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageReport;
import io.github.yazeedx0.usagegate.usage.UsageStream;
import java.io.IOException;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.Test;

/**
 * The pure categories of contracts/conformance. {@link ConformanceWireTest} covers the others.
 * Pricing, bounds and envelopes are the server's, and ai_sdk belongs to the TypeScript SDK.
 */
class ConformanceTest {

    @Test
    void coversEveryCategory() throws IOException {
        assertEquals(
                List.of(
                        "money",
                        "pricing",
                        "measurements",
                        "bounds",
                        "envelopes",
                        "usage",
                        "streaming",
                        "ai_sdk",
                        "facts",
                        "retry",
                        "errors",
                        "lifecycle"),
                Fixtures.load("manifest.json").texts("categories"));
    }

    @Test
    void money() throws IOException {
        Case data = Fixtures.load("money.json");
        for (Case item : data.cases("nano_from_usd")) {
            assertEquals(item.integer("rounded"), Money.fromUsd(item.text("usd")), item.id());
        }
        for (Case item : data.cases("sum_nano")) {
            long[] values =
                    item.texts("values").stream().mapToLong(Long::parseLong).toArray();
            assertEquals(item.integer("total"), Money.sum(values), item.id());
        }
        long[] oversized = data.child("oversized_sum_error").texts("values").stream()
                .mapToLong(Long::parseLong)
                .toArray();
        assertThrows(ArithmeticException.class, () -> Money.sum(oversized));
        for (Case item : data.cases("format_usd")) {
            assertEquals(item.text("text"), Money.format(item.integer("nanos"), (int) item.integer("places")));
        }
        for (Case item : data.cases("lossless_json")) {
            Case decoded = new Case(Json.parseObject(item.text("json")));
            assertEquals(item.integer("value"), decoded.integer(item.text("field")), item.id());
        }
    }

    @Test
    void measurements() throws IOException {
        Case data = Fixtures.load("measurements.json");
        for (Case item : data.cases("cases")) {
            Measurement measurement =
                    RequestReader.measure(item.text("provider"), item.text("api"), item.json("request"));
            assertEquals(
                    Json.canonical(item.raw("expected")),
                    Json.canonical(AdmissionClient.document(measurement)),
                    item.id());
        }
        for (Case item : data.cases("errors")) {
            UnboundedRequestException error = assertThrows(
                    UnboundedRequestException.class,
                    () -> Bound.measured(item.text("provider"), item.text("api"), item.json("request")),
                    item.id());
            assertEquals(0, error.status(), item.id());
            assertFalse(error.toString().contains("secret"), item.id());
        }
    }

    /** Compares the report as it is shipped, with every field that the fixture names. */
    private static void check(Case item, UsageReport report) {
        Fact fact = Fact.finished(
                "r",
                2,
                Instant.EPOCH,
                new Fact.Finish(1, "i", "reported", 200, "", null, new Fact.PricedUsage(report, "m", Map.of())));
        String encoded = new String(fact.encode("s", 1), StandardCharsets.UTF_8);
        assertFalse(encoded.contains("PRIVATE"), item.id());
        Map<String, @Nullable Object> sent =
                new Case(Json.parseObject(encoded)).child("report").fields();
        item.child("report")
                .fields()
                .forEach((name, expected) ->
                        assertEquals(comparable(expected), comparable(sent.get(name)), () -> item.id() + " " + name));
    }

    /** Decimal text may be written in several ways, such as 1.50 and 1.5. */
    private static @Nullable Object comparable(@Nullable Object value) {
        Map<String, @Nullable Object> object = Json.object(value);
        List<@Nullable Object> list = Json.list(value);
        if (object != null) {
            Map<String, @Nullable Object> result = new HashMap<>();
            object.forEach((name, item) -> result.put(name, comparable(item)));
            return result;
        }
        if (list != null) {
            List<@Nullable Object> result = new ArrayList<>();
            list.forEach(item -> result.add(comparable(item)));
            return result;
        }
        if (value instanceof String text) {
            try {
                return new BigDecimal(text).stripTrailingZeros();
            } catch (NumberFormatException e) {
                return text;
            }
        }
        return value;
    }

    @Test
    void usage() throws IOException {
        Case data = Fixtures.load("usage.json");
        List<Case> cases = new ArrayList<>(data.cases("cases"));
        cases.addAll(data.cases("errors")); // contradictory counters are reported as they are
        for (Case item : cases) {
            check(item, Usage.fromResponse(item.text("provider"), item.text("api"), item.json("payload")));
        }
    }

    @Test
    void streaming() throws IOException {
        for (Case item : Fixtures.load("streaming.json").cases("cases")) {
            UsageStream stream = Usage.stream(item.text("provider"), item.text("api"));
            for (Object event : item.list("events")) {
                stream.feed(Json.compact(event).getBytes(StandardCharsets.UTF_8));
            }
            check(item, stream.finish(item.flag("interrupted")));
        }
    }

    @Test
    void canonicalJsonMatchesTheOtherSdks() {
        // json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) in Python,
        // which sorts U+FF61 before U+1F600 although its UTF-16 units compare the other way round.
        Object value = Json.parse(
                "{\"\\ud83d\\ude00\":1,\"\\uff61\":2,\"é\":\"<&>\\u2028\\u0001\\b\",\"a\":[1,9007199254740993,null,true],\"Z\":{}}");
        assertEquals(
                "{\"Z\":{},\"a\":[1,9007199254740993,null,true],\"é\":\"<&>\u2028\\u0001\\b\",\"\uff61\":2,\"\ud83d\ude00\":1}",
                Json.canonical(value));
    }
}
