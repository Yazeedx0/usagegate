package io.github.yazeedx0.usagegate.internal;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.yazeedx0.usagegate.pricing.Measurement;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

/** What the shared fixtures do not cover. */
class RequestReaderTest {
    private static Measurement measure(String provider, String api, String body) {
        return RequestReader.measure(provider, api, body.getBytes(StandardCharsets.UTF_8));
    }

    private static Measurement gemini(String config) {
        return measure(
                Usage.GOOGLE,
                Usage.GENERATE_CONTENT,
                "{\"model\":\"g\",\"contents\":\"hi\",\"config\":" + config + "}");
    }

    @Test
    void anEmptyFieldDoesNotHideItsOtherSpelling() {
        assertEquals(
                List.of("cache_storage"),
                gemini("{\"cached_content\":\"\",\"cachedContent\":\"c\"}").unsupported());
        assertTrue(gemini("{\"thinking_config\":{},\"thinkingConfig\":{\"thinkingBudget\":0}}")
                .reasoningDisabled());
        assertEquals(
                5,
                gemini("{\"system_instruction\":{},\"systemInstruction\":\"abc\"}")
                        .textBytes());
    }

    @Test
    void restRequestsKeepGeminiSettingsBesideTheConfiguration() {
        Measurement measurement = measure(
                Usage.GOOGLE,
                Usage.GENERATE_CONTENT,
                "{\"model\":\"g\",\"contents\":\"hi\",\"systemInstruction\":\"abc\",\"cachedContent\":\"c\","
                        + "\"generationConfig\":{\"maxOutputTokens\":7}}");
        assertEquals(5, measurement.textBytes());
        assertEquals(2, measurement.messages());
        assertEquals(7L, measurement.outputCap());
        assertEquals(List.of("cache_storage"), measurement.unsupported());
    }

    @Test
    void compatibleProvidersAreMeasuredLikeTheirProtocol() {
        Measurement measurement =
                measure("groq", Usage.CHAT_COMPLETIONS, "{\"model\":\"llama\",\"messages\":[\"hello\"]}");
        assertEquals("groq", measurement.provider());
        assertEquals(Usage.OPENAI, measurement.protocol());
        assertEquals(5, measurement.textBytes());
    }

    @Test
    void theLimitsOfTheContractAreCheckedBeforeAnyRequest() {
        String chat = "{\"model\":\"m\",\"messages\":[],";
        assertEquals(
                1_000_000_000_000L,
                measure(Usage.OPENAI, Usage.CHAT_COMPLETIONS, chat + "\"max_tokens\":1000000000000}")
                        .outputCap());
        // The outermost value has depth 0, and 64 is the last one that is read.
        String deepest = "[".repeat(65) + "]".repeat(65);
        measure(Usage.OPENAI, Usage.CHAT_COMPLETIONS, "{\"model\":\"m\",\"messages\":" + deepest + "}");
        String deep = "[" + deepest + "]";
        for (String body : List.of(
                chat + "\"max_tokens\":1000000000001}",
                chat + "\"n\":1000001}",
                "{\"model\":\"" + "m".repeat(257) + "\",\"messages\":[]}",
                "{\"model\":\"m\",\"messages\":" + deep + "}",
                chat + "\"response_format\":" + deep + "}")) {
            assertThrows(
                    UnboundedRequestException.class,
                    () -> measure(Usage.OPENAI, Usage.CHAT_COMPLETIONS, body),
                    () -> body.substring(0, 60));
        }
        assertThrows(UnboundedRequestException.class, () -> measure(Usage.OPENAI, "batches", "{\"model\":\"m\"}"));
    }

    @Test
    void parametersOfAStatedBoundNeverHoldContent() {
        assertEquals(
                Map.of("service_tier", "flex", "speed", "unrecognized"),
                RequestReader.requested(
                        Usage.MESSAGES,
                        Json.parseObject("{\"service_tier\":\"flex\",\"speed\":\"two words\",\"inference_geo\":7}"
                                .getBytes(StandardCharsets.UTF_8))));
    }
}
