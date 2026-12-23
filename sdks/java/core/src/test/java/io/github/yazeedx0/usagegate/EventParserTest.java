package io.github.yazeedx0.usagegate;

import static org.junit.jupiter.api.Assertions.assertEquals;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;

class EventParserTest {
    private static byte[] utf8(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }

    @Test
    void anySplitGivesTheSameEvents() {
        byte[] text = utf8("\uFEFFevent: a\r\ndata: one\r\n\r\n: comment\ndata:two\ndata: lines\n\n"
                + "data: [DONE]\r\rdata\rdata: x\r\rdata: last");
        for (int size = 1; size <= text.length; size++) {
            List<String> events = new ArrayList<>();
            AtomicInteger oversized = new AtomicInteger();
            EventParser parser = new EventParser(
                    event -> events.add(new String(event, StandardCharsets.UTF_8)), oversized::incrementAndGet);
            for (int at = 0; at < text.length; at += size) {
                parser.write(text, at, Math.min(size, text.length - at));
            }
            parser.end();
            assertEquals(List.of("one", "two\nlines", "\nx", "last"), events, "chunks of " + size);
            assertEquals(0, oversized.get());
        }
    }

    @Test
    void oversizedEventsAreDropped() {
        List<String> events = new ArrayList<>();
        AtomicInteger oversized = new AtomicInteger();
        EventParser parser = new EventParser(
                event -> events.add(new String(event, StandardCharsets.UTF_8)), oversized::incrementAndGet, 1000);
        byte[] block = utf8("x".repeat(100));
        parser.write(utf8("data: before\n\ndata: "), 0, 20);
        for (int i = 0; i < 12; i++) {
            parser.write(block, 0, block.length);
        }
        byte[] rest = utf8("\ndata: rest\n\ndata: after\n\n");
        parser.write(rest, 0, rest.length);
        assertEquals(List.of("before", "after"), events);
        assertEquals(1, oversized.get());
    }
}
