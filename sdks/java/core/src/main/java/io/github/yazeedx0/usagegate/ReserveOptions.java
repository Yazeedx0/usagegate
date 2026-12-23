package io.github.yazeedx0.usagegate;

import io.github.yazeedx0.usagegate.internal.Texts;
import io.github.yazeedx0.usagegate.internal.Uuid7;
import java.util.HashMap;
import java.util.Map;
import org.jspecify.annotations.Nullable;

/** Attributes a call to budgets. Instances are immutable. */
public final class ReserveOptions {
    static final ReserveOptions NONE = new ReserveOptions(Map.of(), null, null);

    private static final int MAX_TAGS = 32;
    private static final int MAX_TAG_LENGTH = 128;
    private static final String CUSTOMER_TAG = "customer";

    private final Map<String, String> tags;
    private final @Nullable String customer;
    private final @Nullable String logicalCallId;

    private ReserveOptions(Map<String, String> tags, @Nullable String customer, @Nullable String logicalCallId) {
        this.tags = Map.copyOf(tags);
        this.customer = customer;
        this.logicalCallId = logicalCallId;
    }

    /**
     * Returns options with tags. Tags select the budgets that apply; they are added to the tags of
     * the client.
     *
     * @param tags names and values, each 1 to 128 characters
     * @return the options
     */
    public static ReserveOptions tags(Map<String, String> tags) {
        requireTags(tags);
        return new ReserveOptions(tags, null, null);
    }

    /**
     * Returns options for a customer.
     *
     * @param id the customer id, 1 to 128 characters. An empty id is refused, because it is usually
     *     a bug in the caller and not a call without a customer.
     * @return the options
     */
    public static ReserveOptions customer(String id) {
        return NONE.withCustomer(id);
    }

    /**
     * Sets the customer that the call is for.
     *
     * @param id the customer id, 1 to 128 characters
     * @return new options
     */
    public ReserveOptions withCustomer(String id) {
        Texts.require("a customer id", id, MAX_TAG_LENGTH);
        return new ReserveOptions(tags, id, logicalCallId);
    }

    /**
     * Groups several reservations into one logical call. Without it, each reservation gets its own.
     *
     * @param id a UUIDv7
     * @return new options
     */
    public ReserveOptions withLogicalCallId(String id) {
        if (!Uuid7.isVersion7(id)) {
            throw new IllegalArgumentException("the logical call id must be a lower-case UUIDv7");
        }
        return new ReserveOptions(tags, customer, id);
    }

    @Nullable
    String customer() {
        return customer;
    }

    @Nullable
    String logicalCallId() {
        return logicalCallId;
    }

    static void requireTags(Map<String, String> tags) {
        if (tags.size() > MAX_TAGS) {
            throw new IllegalArgumentException("at most " + MAX_TAGS + " tags are allowed, got " + tags.size());
        }
        tags.forEach((name, value) -> {
            Texts.require("a tag name", name, MAX_TAG_LENGTH);
            Texts.require("the value of tag " + name, value, MAX_TAG_LENGTH);
            if (value.equals("*")) {
                throw new IllegalArgumentException("tag " + name + ": the value * is reserved for budget selectors");
            }
        });
    }

    /** Returns the tags of the reservation, including the customer. */
    Map<String, String> effectiveTags(Map<String, String> defaults) {
        Map<String, String> effective = new HashMap<>(defaults);
        effective.putAll(tags);
        if (customer != null) {
            String tagged = effective.put(CUSTOMER_TAG, customer);
            if (tagged != null && !tagged.equals(customer)) {
                throw new IllegalArgumentException("the customer tag contradicts the customer id");
            }
        }
        requireTags(effective);
        return Map.copyOf(effective);
    }
}
