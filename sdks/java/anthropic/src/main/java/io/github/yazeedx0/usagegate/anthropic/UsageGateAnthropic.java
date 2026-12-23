package io.github.yazeedx0.usagegate.anthropic;

import com.anthropic.client.AnthropicClient;
import com.anthropic.client.AnthropicClientAsync;
import com.anthropic.core.ClientOptions;
import io.github.yazeedx0.usagegate.Guard;

/**
 * Guards clients of the official Anthropic SDK.
 *
 * <p>The guarded client has the same type and returns the same responses, streams and exceptions.
 * Its own retries are off: UsageGate repeats failed attempts, because each one may be billed and
 * needs its own dispatch record. Do not turn them on again with {@code withOptions}; every retry
 * would be a new call with its own reservation.
 *
 * <p>Wrapping is cheap and shares the connections of the original client, so an application can wrap
 * one client for each customer. As with every client that the SDK derives, closing a guarded client
 * closes the shared connections: close only the original one.
 */
public final class UsageGateAnthropic {
    private UsageGateAnthropic() {}

    /**
     * Guards a client.
     *
     * @param client the original client; it stays usable, but calls through it are not metered
     * @param guard decides how calls are admitted, attributed and repeated
     * @return a guarded client that shares the connections of the original one
     */
    public static AnthropicClient wrap(AnthropicClient client, Guard guard) {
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
    public static AnthropicClientAsync wrap(AnthropicClientAsync client, Guard guard) {
        return client.withOptions(options -> install(options, guard));
    }

    private static void install(ClientOptions.Builder options, Guard guard) {
        options.maxRetries(0);
        options.addInterceptor(next -> new GuardedHttpClient(next, guard));
    }
}
