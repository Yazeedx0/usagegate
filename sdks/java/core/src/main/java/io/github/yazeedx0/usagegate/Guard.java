package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Json;
import io.github.yazeedx0.usagegate.internal.JsonException;
import io.github.yazeedx0.usagegate.internal.RequestReader;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import io.github.yazeedx0.usagegate.usage.Usage;
import java.io.IOException;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.CancellationException;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.Future;
import java.util.concurrent.RejectedExecutionException;
import java.util.function.BiPredicate;
import java.util.function.Consumer;
import org.jspecify.annotations.Nullable;

/**
 * Guards provider requests: it reserves the worst-case cost of a request, records each attempt
 * before it is sent, repeats failed attempts, and settles the usage that the provider reports.
 *
 * <p>Guards are immutable and cheap. The {@code with} methods return changed copies, so an
 * application can derive one for each customer or call. The modules {@code usagegate-openai} and
 * {@code usagegate-anthropic} connect a guard to the official SDKs; {@link #send} connects it to
 * any HTTP client.
 */
public final class Guard {
    private record Target(String provider, String api) {}

    private static final Set<String> FREE_METHODS = Set.of("GET", "HEAD", "DELETE", "OPTIONS");
    private static final Map<String, String> KNOWN_HOSTS =
            Map.of("api.openai.com", Usage.OPENAI, "api.anthropic.com", Usage.ANTHROPIC);
    /** The last path segments of the metered endpoints. */
    private static final Map<String, Map<String, String>> ENDPOINTS = Map.of(
            Usage.OPENAI,
            Map.of(
                    "/chat/completions", Usage.CHAT_COMPLETIONS,
                    "/responses", Usage.RESPONSES,
                    "/embeddings", Usage.EMBEDDINGS),
            Usage.ANTHROPIC,
            Map.of("/messages", Usage.MESSAGES));

    /** The settings of a guard. Only the {@code with} methods copy it. */
    private static final class Settings {
        Map<String, String> hosts = KNOWN_HOSTS;
        int maxRetries = RetryProfile.DEFAULT_MAX_RETRIES;
        BiPredicate<String, URI> unmetered = (method, uri) -> false;
        ReserveOptions options = ReserveOptions.NONE;

        @Nullable
        Bound bound;

        boolean strict;
        Consumer<Settled> onSettled = settled -> {};

        Settings copy() {
            Settings copy = new Settings();
            copy.hosts = hosts;
            copy.maxRetries = maxRetries;
            copy.unmetered = unmetered;
            copy.options = options;
            copy.bound = bound;
            copy.strict = strict;
            copy.onSettled = onSettled;
            return copy;
        }
    }

    private final UsageGate client;
    private final Settings settings;

    Guard(UsageGate client) {
        this(client, new Settings());
    }

    private Guard(UsageGate client, Settings settings) {
        this.client = client;
        this.settings = settings;
    }

    private Guard with(Consumer<Settings> change) {
        Settings changed = settings.copy();
        change.accept(changed);
        return new Guard(client, changed);
    }

    /**
     * Guards another host. {@code api.openai.com} and {@code api.anthropic.com} are known.
     *
     * @param host "name" or "name:port", as in the request URI
     * @param provider whose API and prices the host uses: {@link Usage#OPENAI} or {@link
     *     Usage#ANTHROPIC}
     * @return a new guard
     */
    public Guard withHost(String host, String provider) {
        if (!ENDPOINTS.containsKey(provider)) {
            throw new IllegalArgumentException("a guarded host needs the provider openai or anthropic");
        }
        Map<String, String> hosts = new HashMap<>(settings.hosts);
        hosts.put(host.toLowerCase(Locale.ROOT), provider);
        return with(changed -> changed.hosts = Map.copyOf(hosts));
    }

    /**
     * Sets the number of retries after the first attempt. The default is 2, like in the official
     * SDKs.
     *
     * @param retries from 0 to 999
     * @return a new guard
     */
    public Guard withMaxRetries(int retries) {
        if (retries < 0 || retries >= Reservation.MAX_ATTEMPTS) {
            throw new IllegalArgumentException("maxRetries must be between 0 and " + (Reservation.MAX_ATTEMPTS - 1));
        }
        return with(changed -> changed.maxRetries = retries);
    }

    /**
     * Allows requests that the guard would otherwise refuse, such as batches, files or token
     * counting. UsageGate does not see the cost of what it allows.
     *
     * @param allowed is asked with method and URI, only about requests that the guard cannot meter
     * @return a new guard
     */
    public Guard withUnmetered(BiPredicate<String, URI> allowed) {
        return with(changed -> changed.unmetered = allowed);
    }

    /**
     * Attributes the calls to budgets.
     *
     * @param options tags and customer
     * @return a new guard
     */
    public Guard withOptions(ReserveOptions options) {
        return with(changed -> changed.options = options);
    }

    /**
     * Replaces the bound that the server computes from the request, for requests that it cannot bound,
     * such as image inputs or server-side tools.
     *
     * @param bound its provider, API and model must match the request
     * @return a new guard
     */
    public Guard withBound(Bound bound) {
        return with(changed -> changed.bound = bound);
    }

    /**
     * Refuses calls whose bound is not verified, as {@link UsageGateConfig.Builder#strict} does.
     *
     * @return a new guard
     */
    public Guard withStrict() {
        return with(changed -> changed.strict = true);
    }

    /**
     * Calls a listener once when a call is settled. For a stream that is when its body ends or is
     * closed.
     *
     * @param listener must not block
     * @return a new guard
     */
    public Guard withOnSettled(Consumer<Settled> listener) {
        return with(changed -> changed.onSettled = listener);
    }

    /**
     * Sends a request once.
     *
     * <p>An implementation must not repeat the request, neither after a connection failure nor by
     * following a redirect that resends the body: the guard would not know about the second, possibly
     * billed attempt.
     */
    @FunctionalInterface
    public interface Transport {
        /**
         * Sends a request once.
         *
         * @param request the request
         * @return the response, whatever its status
         * @throws IOException if there is no response
         */
        ProviderResponse send(ProviderRequest request) throws IOException;
    }

    /**
     * Decides what happens to a request.
     *
     * @param method the HTTP method
     * @param uri the full URI
     * @return true if the request must go through {@link #send}; false if it may be sent directly
     * @throws UnguardedRequestException if it must not be sent, because it cannot be metered
     */
    public boolean covers(String method, URI uri) {
        if (FREE_METHODS.contains(method)) {
            return false; // retrieval and housekeeping: no model runs
        }
        try {
            target(method, uri);
            return true;
        } catch (UnguardedRequestException refused) {
            if (settings.unmetered.test(method, uri)) {
                return false;
            }
            throw refused;
        }
    }

    private Target target(String method, URI uri) {
        String name = String.valueOf(uri.getHost()).toLowerCase(Locale.ROOT);
        String host = uri.getPort() < 0 ? name : name + ":" + uri.getPort();
        String provider = settings.hosts.get(host);
        if (provider == null) {
            throw new UnguardedRequestException("host \"" + host + "\" is not mapped to a provider with withHost");
        }
        String path = String.valueOf(uri.getPath());
        if (path.endsWith("/")) {
            path = path.substring(0, path.length() - 1);
        }
        if (method.equals("POST")) {
            for (Map.Entry<String, String> endpoint :
                    ENDPOINTS.getOrDefault(provider, Map.of()).entrySet()) {
                if (path.endsWith(endpoint.getKey())) {
                    return new Target(provider, endpoint.getValue());
                }
            }
        }
        throw new UnguardedRequestException(method + " " + path + " is not a metered endpoint");
    }

    /**
     * Sends a guarded request. Error responses are returned like others, after the retries.
     *
     * @param request a request that {@link #covers} accepts
     * @param next sends one attempt
     * @return the response. Close it: a stream is settled when its body ends or is closed.
     * @throws IOException the failure of the last attempt
     * @throws BudgetExceededException if a budget denies the call
     * @throws UnboundedRequestException if the cost has no bound, or none that strict enforcement
     *     accepts
     * @throws EnforcementUnavailableException if the server does not decide in time
     * @throws IncompatibleServerException if the server is older than this SDK needs
     * @throws SpoolUnavailableException if the dispatch cannot be recorded
     */
    public ProviderResponse send(ProviderRequest request, Transport next) throws IOException {
        Target target = target(request.method(), request.uri());
        if (request.headers()
                .firstValue("Content-Encoding")
                .filter(encoding -> !encoding.equalsIgnoreCase("identity"))
                .isPresent()) {
            throw new UnguardedRequestException("the request body is compressed");
        }
        Map<String, @Nullable Object> fields;
        try {
            fields = Json.parseObject(request.body());
        } catch (JsonException e) {
            throw new UnguardedRequestException("the request body is not a JSON object");
        }
        byte[] body = target.api().equals(Usage.CHAT_COMPLETIONS)
                ? requestStreamUsage(request.body(), fields)
                : request.body();
        Bound bound = bound(target, fields);
        return new Exchange(
                        client,
                        reserve(bound),
                        target.provider(),
                        target.api(),
                        settings.maxRetries,
                        settings.onSettled)
                .run(request, body, next);
    }

    private Reservation reserve(Bound bound) {
        return client.reserve(bound, settings.options, settings.strict);
    }

    private Bound bound(Target target, Map<String, @Nullable Object> fields) {
        Bound bound = settings.bound;
        if (bound == null) {
            return Bound.measured(target.provider(), target.api(), fields);
        }
        if (!bound.provider().equals(target.provider())
                || !bound.api().equals(target.api())
                || !bound.model().equals(fields.get("model"))) {
            throw new IllegalArgumentException("the bound is for " + bound.provider() + "/" + bound.api() + " "
                    + bound.model() + ", the request is " + target.provider() + "/" + target.api() + " "
                    + fields.get("model"));
        }
        return bound.requested() != null ? bound : bound.withRequested(RequestReader.requested(target.api(), fields));
    }

    /** Chat streams report usage only on request, so the option is added unless the caller set it. */
    private static byte[] requestStreamUsage(byte[] body, Map<String, @Nullable Object> fields) {
        if (!Boolean.TRUE.equals(fields.get("stream"))) {
            return body;
        }
        Map<String, @Nullable Object> options = new LinkedHashMap<>();
        if (fields.get("stream_options") != null) {
            Map<String, @Nullable Object> given = Json.object(fields.get("stream_options"));
            if (given == null) {
                throw new UnguardedRequestException("stream_options is not an object");
            }
            options.putAll(given);
        }
        if (options.containsKey("include_usage")) {
            return body;
        }
        options.put("include_usage", true);
        Map<String, @Nullable Object> changed = new LinkedHashMap<>(fields);
        changed.put("stream_options", options);
        return Json.compact(changed).getBytes(StandardCharsets.UTF_8);
    }

    /**
     * Runs a blocking guarded call on a thread of the client's executor. Cancelling the future
     * interrupts the call, which counts a dispatched attempt as uncertain.
     *
     * @param <T> the type of the response
     * @param call usually calls {@link #send}; its transport must react to an interruption
     * @return the result of the call, or its exception
     */
    public <T extends AutoCloseable> CompletableFuture<T> async(Callable<T> call) {
        CompletableFuture<T> result = new CompletableFuture<>();
        Future<?> task;
        try {
            task = client.asyncExecutor().submit(() -> {
                try {
                    T response = call.call();
                    if (!result.complete(response)) {
                        response.close(); // the caller has cancelled
                    }
                } catch (Throwable e) {
                    result.completeExceptionally(e);
                }
            });
        } catch (RejectedExecutionException e) {
            result.completeExceptionally(new UsageGateException("too many guarded calls at the same time", e));
            return result;
        }
        CompletableFuture<?> unused = result.whenComplete((response, failure) -> {
            if (failure instanceof CancellationException) {
                task.cancel(true);
            }
        });
        return result;
    }
}
