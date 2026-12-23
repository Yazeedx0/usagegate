package io.github.yazeedx0.usagegate.examples;

import com.openai.client.OpenAIClient;
import com.openai.client.okhttp.OpenAIOkHttpClient;
import com.openai.models.chat.completions.ChatCompletion;
import com.openai.models.chat.completions.ChatCompletionCreateParams;
import io.github.yazeedx0.usagegate.BudgetExceededException;
import io.github.yazeedx0.usagegate.Guard;
import io.github.yazeedx0.usagegate.ReserveOptions;
import io.github.yazeedx0.usagegate.UsageGate;
import io.github.yazeedx0.usagegate.UsageGateConfig;
import io.github.yazeedx0.usagegate.openai.UsageGateOpenAI;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.net.URI;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

/**
 * One budgeted chat completion with the official OpenAI SDK. It needs USAGEGATE_URL,
 * USAGEGATE_API_KEY and OPENAI_API_KEY. It calls the paid OpenAI API, unless OPENAI_BASE_URL names
 * another server, such as the fake provider of this repository.
 */
public final class OpenAiChat {
    private OpenAiChat() {}

    public static void main(String[] arguments) {
        Map<String, String> environment = System.getenv();
        UsageGateConfig config = UsageGateConfig.builder(
                        environment.getOrDefault("USAGEGATE_URL", ""),
                        environment.getOrDefault("USAGEGATE_API_KEY", ""),
                        Path.of("usagegate-spool")) // use a persistent directory in production
                .build();
        try (UsageGate usageGate = UsageGate.open(config)) {
            Guard guard = usageGate.guard();
            String baseUrl = environment.get("OPENAI_BASE_URL");
            if (baseUrl != null) {
                // Hosts that UsageGate does not know are refused until you say whose API they speak.
                guard = guard.withHost(URI.create(baseUrl).getAuthority(), Usage.OPENAI);
            }
            System.out.println(ask(OpenAIOkHttpClient.fromEnv(), guard));
        } catch (BudgetExceededException e) {
            System.err.println("The budget is used up, and the request was not sent: " + e.getMessage());
            System.exit(1);
        }
    }

    static String ask(OpenAIClient original, Guard guard) {
        OpenAIClient client = UsageGateOpenAI.wrap(
                original,
                guard.withOptions(ReserveOptions.tags(Map.of("team", "search")).withCustomer("cust-A"))
                        .withOnSettled(settled -> System.err.println("cost evidence: " + settled.outcome())));
        ChatCompletion completion = client.chat()
                .completions()
                .create(ChatCompletionCreateParams.builder()
                        .model("gpt-4o-mini")
                        .maxCompletionTokens(100)
                        .addUserMessage("Say hello.")
                        .build());
        return completion.choices().orElse(List.of()).stream()
                .findFirst()
                .flatMap(ChatCompletion.Choice::message)
                .flatMap(message -> message.content())
                .orElse("");
    }
}
