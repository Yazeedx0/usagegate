package io.github.yazeedx0.usagegate;

import static org.junit.jupiter.api.Assertions.assertFalse;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonNumber;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.jspecify.annotations.Nullable;
import org.junit.jupiter.api.Assumptions;

/** Reads the fixtures in contracts/conformance, which every UsageGate SDK shares. */
final class Fixtures {
    private Fixtures() {}

    /** USAGEGATE_REQUIRE_CONFORMANCE=1 forbids skipping when the fixtures are absent. */
    static byte[] bytes(String name) throws IOException {
        String directory = System.getenv("USAGEGATE_CONFORMANCE_DIR");
        Path path = Path.of(directory == null ? "../../../contracts/conformance" : directory, name);
        if (!"1".equals(System.getenv("USAGEGATE_REQUIRE_CONFORMANCE"))) {
            Assumptions.assumeTrue(Files.exists(path), "conformance fixtures are not available at " + path);
        }
        return Files.readAllBytes(path);
    }

    static Case load(String name) throws IOException {
        return new Case(Json.parseObject(bytes(name)));
    }

    /** One JSON object of a fixture. */
    record Case(Map<String, @Nullable Object> fields) {
        String id() {
            return fields.get("id") instanceof String id ? id : fields.toString();
        }

        @Nullable
        Object raw(String name) {
            return fields.get(name);
        }

        boolean has(String name) {
            return fields.get(name) != null;
        }

        String text(String name) {
            if (fields.get(name) instanceof String text) {
                return text;
            }
            throw new AssertionError(id() + " has no text " + name);
        }

        @Nullable
        String optionalText(String name) {
            return has(name) ? text(name) : null;
        }

        /** Reads an amount or count, given as a number or as a decimal string. */
        long integer(String name) {
            return integer(fields.get(name));
        }

        static long integer(@Nullable Object value) {
            return value instanceof JsonNumber number
                    ? Long.parseLong(number.text())
                    : Long.parseLong(String.valueOf(value));
        }

        boolean flag(String name) {
            return Boolean.TRUE.equals(fields.get(name));
        }

        Instant time(String name) {
            return OffsetDateTime.parse(text(name)).toInstant();
        }

        Case child(String name) {
            Map<String, @Nullable Object> object = Json.object(fields.get(name));
            if (object == null) {
                throw new AssertionError(id() + " has no object " + name);
            }
            return new Case(object);
        }

        byte[] json(String name) {
            return Json.compact(fields.get(name)).getBytes(StandardCharsets.UTF_8);
        }

        List<@Nullable Object> list(String name) {
            List<@Nullable Object> list = Json.list(fields.get(name));
            if (list == null) {
                throw new AssertionError(id() + " has no list " + name);
            }
            return list;
        }

        List<String> texts(String name) {
            return list(name).stream().map(String.class::cast).toList();
        }

        /** Returns a section. An empty one would silently test nothing, for example after a rename. */
        List<Case> cases(String name) {
            List<Case> cases = new ArrayList<>();
            for (Object item : list(name)) {
                Map<String, @Nullable Object> object = Json.object(item);
                if (object == null) {
                    throw new AssertionError(name + " holds something else than objects");
                }
                cases.add(new Case(object));
            }
            assertFalse(cases.isEmpty(), name + " is empty");
            return cases;
        }

        Map<String, String> textMap(String name) {
            Map<String, String> result = new HashMap<>();
            if (has(name)) {
                child(name).fields.forEach((key, value) -> result.put(key, (String) value));
            }
            return result;
        }

        Map<String, Long> counts(String name) {
            Map<String, Long> result = new HashMap<>();
            if (has(name)) {
                child(name).fields.forEach((key, value) -> result.put(key, integer(value)));
            }
            return result;
        }
    }
}
