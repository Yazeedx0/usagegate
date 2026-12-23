package io.github.yazeedx0.usagegate.examples

import com.anthropic.client.AnthropicClient
import com.anthropic.client.okhttp.AnthropicOkHttpClient
import com.anthropic.models.messages.MessageCreateParams
import io.github.yazeedx0.usagegate.BudgetExceededException
import io.github.yazeedx0.usagegate.Guard
import io.github.yazeedx0.usagegate.ReserveOptions
import io.github.yazeedx0.usagegate.UsageGate
import io.github.yazeedx0.usagegate.UsageGateConfig
import io.github.yazeedx0.usagegate.anthropic.UsageGateAnthropic
import io.github.yazeedx0.usagegate.usage.Usage
import java.net.URI
import java.nio.file.Path
import kotlin.system.exitProcess

/**
 * One budgeted, streamed message with the official Anthropic SDK. It needs USAGEGATE_URL,
 * USAGEGATE_API_KEY and ANTHROPIC_API_KEY. It calls the paid Anthropic API, unless
 * ANTHROPIC_BASE_URL names another server, such as the fake provider of this repository.
 */
fun main() {
    val config =
        UsageGateConfig.builder(
                System.getenv("USAGEGATE_URL").orEmpty(),
                System.getenv("USAGEGATE_API_KEY").orEmpty(),
                Path.of("usagegate-spool"), // use a persistent directory in production
            )
            .build()
    try {
        UsageGate.open(config).use { usageGate ->
            val baseUrl = System.getenv("ANTHROPIC_BASE_URL")
            val guard =
                if (baseUrl == null) usageGate.guard()
                // Hosts that UsageGate does not know are refused until you say whose API they
                // speak.
                else usageGate.guard().withHost(URI.create(baseUrl).authority, Usage.ANTHROPIC)
            streamGreeting(AnthropicOkHttpClient.fromEnv(), guard) { print(it) }
            println()
        }
    } catch (e: BudgetExceededException) {
        System.err.println("The budget is used up, and the request was not sent: ${e.message}")
        exitProcess(1)
    }
}

internal fun streamGreeting(original: AnthropicClient, guard: Guard, show: (String) -> Unit) {
    val client =
        UsageGateAnthropic.wrap(
            original,
            guard
                .withOptions(ReserveOptions.tags(mapOf("team" to "search")).withCustomer("cust-A"))
                .withOnSettled { System.err.println("cost evidence: ${it.outcome()}") },
        )
    val message =
        MessageCreateParams.builder()
            .model("claude-3-5-haiku-latest")
            .maxTokens(100)
            .addUserMessage("Say hello.")
            .build()
    // Always close the stream: that settles its cost.
    client.messages().createStreaming(message).use { events ->
        for (event in events.stream()) {
            event.contentBlockDelta().flatMap { it.delta().text() }.ifPresent { show(it.text()) }
        }
    }
}
