package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.RequestReader;
import io.github.yazeedx0.usagegate.internal.Texts;
import io.github.yazeedx0.usagegate.money.Money;
import io.github.yazeedx0.usagegate.pricing.BoundQuality;
import io.github.yazeedx0.usagegate.pricing.Measurement;
import io.github.yazeedx0.usagegate.pricing.Quote;
import io.github.yazeedx0.usagegate.pricing.UnboundedRequestException;
import java.util.Map;
import org.jspecify.annotations.Nullable;

/**
 * An upper bound for the cost of one attempt. The server computes it from the measured request, or
 * the caller states it.
 */
public final class Bound {
    private final String provider;
    private final String api;
    private final String model;
    private final @Nullable Map<String, String> requested;
    private final @Nullable Measurement measurement;
    private final @Nullable Long nano;
    private final @Nullable BoundQuality quality;

    private Bound(
            String provider,
            String api,
            String model,
            @Nullable Map<String, String> requested,
            @Nullable Measurement measurement,
            @Nullable Long nano,
            @Nullable BoundQuality quality) {
        this.provider = provider;
        this.api = api;
        this.model = model;
        this.requested = requested;
        this.measurement = measurement;
        this.nano = nano;
        this.quality = quality;
    }

    /**
     * Returns a bound that the caller vouches for. It is provisional: strict budgets do not accept
     * it, because nothing verifies it.
     *
     * @param nano the worst-case cost of one attempt in nano-USD, at least 1
     * @param provider the provider name, such as {@code openai}
     * @param api the API name, such as {@code chat.completions}
     * @param model the model name in the request
     * @return the bound
     */
    public static Bound manual(long nano, String provider, String api, String model) {
        if (nano < 1 || nano > Money.MAX_BOUND_NANO) {
            throw new IllegalArgumentException(
                    "a bound must be between 1 and " + Money.MAX_BOUND_NANO + " nano-USD, got " + nano);
        }
        Texts.require("the provider of a bound", provider, Texts.MAX_NAME);
        Texts.require("the API of a bound", api, Texts.MAX_NAME);
        Texts.require("the model of a bound", model, Texts.MAX_NAME);
        return new Bound(provider, api, model, null, null, nano, BoundQuality.PROVISIONAL);
    }

    /**
     * Measures a request, so that the server computes its bound at admission. That needs no request
     * of its own, unlike {@link UsageGate#quote}. Only sizes and price-relevant parameters leave
     * the process.
     *
     * @param provider the provider that is paid, such as {@code google}
     * @param api the API name, such as {@code generate_content}
     * @param body the JSON body of the request
     * @return the bound; its amount is not known before the admission
     * @throws UnboundedRequestException if the request cannot be measured
     */
    public static Bound measured(String provider, String api, byte[] body) {
        return measured(RequestReader.measure(provider, api, body), null, null);
    }

    static Bound measured(String provider, String api, Map<String, @Nullable Object> request) {
        return measured(RequestReader.measure(provider, api, request), null, null);
    }

    /**
     * Returns the bound of a quoted request. Admission computes the amount again, with the prices of
     * that moment.
     *
     * @param quote a quote from {@link UsageGate#quote}
     * @return the bound
     */
    public static Bound of(Quote quote) {
        return measured(quote.measurement(), quote.holdNano(), quote.quality());
    }

    private static Bound measured(Measurement measurement, @Nullable Long nano, @Nullable BoundQuality quality) {
        return new Bound(
                measurement.provider(),
                measurement.api(),
                measurement.model(),
                measurement.requested(),
                measurement,
                nano,
                quality);
    }

    /**
     * Replaces the price-relevant request parameters. The server needs them to price usage that does
     * not say how it was executed.
     *
     * @param attributes {@code service_tier}, {@code speed} and {@code inference_geo}, with short
     *     identifiers as values
     * @return a new bound
     * @throws IllegalArgumentException if there is anything else, which the server would refuse
     */
    public Bound withRequested(Map<String, String> attributes) {
        Map<String, String> copy = Map.copyOf(attributes);
        if (!Measurement.isRequestable(copy)) {
            throw new IllegalArgumentException(
                    "a bound accepts service_tier, speed and inference_geo with short identifiers as values");
        }
        return new Bound(
                provider,
                api,
                model,
                copy,
                measurement == null ? null : measurement.withRequested(copy),
                nano,
                quality);
    }

    /** Returns what the server computes the bound from, or null if the caller states the amount. */
    @Nullable
    Measurement measurement() {
        return measurement;
    }

    private static <T> T known(@Nullable T value) {
        if (value == null) {
            throw new IllegalStateException("the server computes this bound at admission");
        }
        return value;
    }

    /**
     * Returns the amount.
     *
     * @return nano-USD
     * @throws IllegalStateException for a bound from {@link #measured}: the server has not computed
     *     it yet
     */
    public long nano() {
        return known(nano);
    }

    /**
     * Returns the provider.
     *
     * @return the provider name
     */
    public String provider() {
        return provider;
    }

    /**
     * Returns the API.
     *
     * @return the API name
     */
    public String api() {
        return api;
    }

    /**
     * Returns the model.
     *
     * @return the model name in the request
     */
    public String model() {
        return model;
    }

    /**
     * Returns the price-relevant request parameters.
     *
     * @return the parameters, or null if they were not given
     */
    public @Nullable Map<String, String> requested() {
        return requested;
    }

    /**
     * Returns the evidence class.
     *
     * @return the quality; only the server can verify a bound
     * @throws IllegalStateException for a bound from {@link #measured}: the server has not computed
     *     it yet
     */
    public BoundQuality quality() {
        return known(quality);
    }
}
