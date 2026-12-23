package io.github.yazeedx0.usagegate.testkit;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.Bound;
import io.github.yazeedx0.usagegate.UsageGate;
import io.github.yazeedx0.usagegate.UsageGateConfig;
import io.github.yazeedx0.usagegate.usage.Usage;
import io.github.yazeedx0.usagegate.usage.UsageRecord;
import io.github.yazeedx0.usagegate.usage.UsageStatus;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.function.UnaryOperator;

/** A client with its own in-memory server. */
public final class TestClient implements AutoCloseable {
    public final MeterServer server;
    public final UsageGate usageGate;
    public final List<Throwable> reported = Collections.synchronizedList(new ArrayList<>());

    public TestClient(Path directory) {
        this(directory, config -> config);
    }

    public TestClient(Path directory, UnaryOperator<UsageGateConfig.Builder> change) {
        server = new MeterServer();
        usageGate = open(server, directory, change, reported);
    }

    public static UsageGate open(
            MeterServer server,
            Path directory,
            UnaryOperator<UsageGateConfig.Builder> change,
            List<Throwable> reported) {
        UsageGateConfig.Builder config = UsageGateConfig.builder(server.url(), MeterServer.API_KEY, directory)
                .admissionTimeout(Duration.ofSeconds(2))
                .onError(reported::add);
        return UsageGate.open(change.apply(config).build());
    }

    public static Bound chatBound(long nano) {
        return Bound.manual(nano, Usage.OPENAI, Usage.CHAT_COMPLETIONS, "gpt-4o-mini");
    }

    public static UsageRecord chatUsage(long input, long output) {
        return new UsageRecord(
                Usage.OPENAI,
                Usage.CHAT_COMPLETIONS,
                "gpt-4o-mini",
                UsageStatus.COMPLETE,
                Map.of("input.text", input, "output.text", output),
                Map.of(),
                List.of(),
                Map.of(),
                "response",
                List.of());
    }

    /** Ships every fact and checks that the server saw exactly these kinds. */
    public void expectFacts(String... kinds) {
        flush();
        assertEquals(List.of(kinds), server.kinds());
    }

    public void flush() {
        assertTrue(usageGate.flush(Duration.ofSeconds(20)), "facts were not shipped: " + reported);
        assertEquals(List.of(), server.problems());
    }

    @Override
    public void close() {
        usageGate.close(Duration.ofSeconds(1));
        server.close();
    }
}
