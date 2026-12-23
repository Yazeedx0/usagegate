package com.example;

import com.anthropic.client.AnthropicClient;
import com.anthropic.client.okhttp.AnthropicOkHttpClient;
import com.openai.client.OpenAIClient;
import com.openai.client.okhttp.OpenAIOkHttpClient;
import com.sun.net.httpserver.HttpServer;
import io.github.yazeedx0.usagegate.UsageGate;
import io.github.yazeedx0.usagegate.UsageGateConfig;
import io.github.yazeedx0.usagegate.anthropic.UsageGateAnthropic;
import io.github.yazeedx0.usagegate.openai.UsageGateOpenAI;
import io.github.yazeedx0.usagegate.pricing.Quote;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;

/** Uses the published artifacts. A stub in this process stands for the UsageGate server. */
public final class App {
    private static final long BOUND_NANO = 9_007_199_254_740_993L; // no double holds it

    public static void main(String[] arguments) throws Exception {
        HttpServer server = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
        server.createContext("/v1/quotes", exchange -> {
            String asked = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
            byte[] answer = ("{\"model\":\"text-embedding-3-small\",\"bound_nano\":" + BOUND_NANO
                            + ",\"bound_quality\":\"provisional\",\"reasons\":[],\"rates\":[],\"input_tokens\":5,"
                            + "\"output_tokens\":0}")
                    .getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().set("UsageGate-Contracts", "measurement=1, report=1");
            exchange.sendResponseHeaders(asked.contains("\"text_bytes\":5,") ? 200 : 400, answer.length);
            exchange.getResponseBody().write(answer);
            exchange.close();
        });
        server.start();
        Path spool = Files.createTempDirectory("spool");
        String url = "http://127.0.0.1:" + server.getAddress().getPort();
        UsageGateConfig config = UsageGateConfig.builder(url, "k", spool).build();
        try (UsageGate usageGate = UsageGate.open(config)) {
            OpenAIClient openAi = OpenAIOkHttpClient.builder().apiKey("k").build();
            AnthropicClient anthropic = AnthropicOkHttpClient.builder().apiKey("k").build();
            UsageGateOpenAI.wrap(openAi, usageGate.guard());
            UsageGateAnthropic.wrap(anthropic, usageGate.guard());
            byte[] request =
                    "{\"model\":\"text-embedding-3-small\",\"input\":\"hello\"}".getBytes(StandardCharsets.UTF_8);
            Quote quote = usageGate.quote(Usage.OPENAI, Usage.EMBEDDINGS, request);
            System.out.println("quoted " + quote.model() + " " + (quote.holdNano() == BOUND_NANO));
            openAi.close();
            anthropic.close();
        } finally {
            server.stop(0);
        }
    }
}
