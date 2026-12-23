package io.github.yazeedx0.usagegate.openai;

import com.openai.client.OpenAIClient;
import com.openai.client.OpenAIClientAsync;
import com.openai.core.ClientOptions;
import com.openai.core.LogLevel;
import com.openai.core.http.HttpClient;
import io.github.yazeedx0.usagegate.Guard;

/**
 * Guards clients of the official OpenAI SDK.
 *
 * <p>The guarded client has the same type and returns the same responses, streams and exceptions.
 * Its own retries are off: UsageGate repeats failed attempts, because each one may be billed and
 * needs its own dispatch record. Do not turn them on again with {@code withOptions}; every retry
 * would be a new call with its own reservation.
 *
 * <p>Wrapping is cheap and shares the connections of the original client, so an application can wrap
 * one client for each customer. Closing a guarded client does not close the original one.
 */
public final class UsageGateOpenAI {
    private UsageGateOpenAI() {}

    /**
     * Guards a client.
     *
     * @param client the original client; it stays usable, but calls through it are not metered
     * @param guard decides how calls are admitted, attributed and repeated
     * @return a guarded client that shares the connections of the original one
     */
    public static OpenAIClient wrap(OpenAIClient client, Guard guard) {
        return client.withOptions(options -> install(options, guard));
    }

    /**
     * Guards an asynchronous client. Each call occupies a thread of the client's executor until the
     * provider answers; see {@code UsageGateConfig.Builder.asyncExecutor}.
     *
     * @param client the original client; it stays usable, but calls through it are not metered
     * @param guard decides how calls are admitted, attributed and repeated
     * @return a guarded client that shares the connections of the original one
     */
    public static OpenAIClientAsync wrap(OpenAIClientAsync client, Guard guard) {
        return client.withOptions(options -> install(options, guard));
    }

    private static void install(ClientOptions.Builder options, Guard guard) {
        options.maxRetries(0);
        // The SDK has no hook around its transport. The client that these options would build does
        // the logging and authentication of each attempt, so the guard goes around all of it.
        HttpClient attempts = options.build().httpClient();
        options.logLevel(LogLevel.OFF);
        options.httpClient(new GuardedHttpClient(attempts, guard));
    }
}
