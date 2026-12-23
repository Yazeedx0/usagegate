package io.github.yazeedx0.usagegate.examples

import com.anthropic.client.okhttp.AnthropicOkHttpClient
import com.openai.client.okhttp.OpenAIOkHttpClient
import io.github.yazeedx0.usagegate.Outcome
import io.github.yazeedx0.usagegate.testkit.FakeProvider
import io.github.yazeedx0.usagegate.testkit.TestClient
import io.github.yazeedx0.usagegate.usage.Usage
import java.net.URI
import java.nio.file.Path
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir

private const val CHAT =
    """{"id":"c","object":"chat.completion","created":1,"model":"gpt-4o-mini","service_tier":"default","choices":[{"index":0,"finish_reason":"stop","logprobs":null,"message":{"role":"assistant","content":"hello","refusal":null}}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}"""

private val EVENTS =
    listOf(
        "message_start" to
            """{"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"claude-3-5-haiku-20241022","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":20,"output_tokens":1,"service_tier":"standard"}}}""",
        "content_block_delta" to
            """{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}""",
        "message_delta" to
            """{"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":7}}""",
        "message_stop" to """{"type":"message_stop"}""",
    )

class ExamplesTest {
    private fun settledOutcomes(
        directory: Path,
        answer: FakeProvider.Handler,
        call: (TestClient, FakeProvider) -> Unit,
    ) =
        TestClient(directory).use { client ->
            FakeProvider(answer).use { provider -> call(client, provider) }
            client.expectFacts("attempt_intent", "attempt_finished", "reservation_settled")
            client.server.field("attempt_finished", "outcome")
        }

    @Test
    fun openAiChat(@TempDir directory: Path) {
        val outcomes =
            settledOutcomes(directory, { _, out -> FakeProvider.json(out, 200, CHAT) }) {
                client,
                provider ->
                val openAi =
                    OpenAIOkHttpClient.builder().apiKey("k").baseUrl("${provider.url()}/v1").build()
                val guard = client.usageGate.guard().withHost(provider.host(), Usage.OPENAI)
                assertEquals("hello", OpenAiChat.ask(openAi, guard))
                openAi.close()
            }
        assertEquals(listOf("reported"), outcomes)
    }

    @Test
    fun anthropicStream(@TempDir directory: Path) {
        val events = EVENTS.joinToString("") { (name, data) -> "event: $name\ndata: $data\n\n" }
        val outcomes =
            settledOutcomes(directory, { _, out -> FakeProvider.stream(out, events, false) }) {
                client,
                provider ->
                val anthropic =
                    AnthropicOkHttpClient.builder().apiKey("k").baseUrl(provider.url()).build()
                val guard = client.usageGate.guard().withHost(provider.host(), Usage.ANTHROPIC)
                val shown = StringBuilder()
                streamGreeting(anthropic, guard) { shown.append(it) }
                assertEquals("hello", shown.toString())
                anthropic.close()
            }
        assertEquals(listOf("reported"), outcomes)
    }

    @Test
    fun customProvider(@TempDir directory: Path) {
        val answer = FakeProvider.Handler { _, out -> FakeProvider.json(out, 200, "12 5") }
        val outcomes =
            settledOutcomes(directory, answer) { client, provider ->
                assertEquals(
                    Outcome.EXACT,
                    CustomProvider.call(client.usageGate, URI.create(provider.url())),
                )
            }
        assertEquals(listOf("exact"), outcomes)
    }
}
