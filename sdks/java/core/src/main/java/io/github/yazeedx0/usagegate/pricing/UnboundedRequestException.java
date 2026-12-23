package io.github.yazeedx0.usagegate.pricing;

import io.github.yazeedx0.usagegate.UsageGateException;
import java.util.ArrayList;
import java.util.List;
import org.jspecify.annotations.Nullable;

/** A request whose cost cannot be bounded well enough to admit it. It was not sent. */
public final class UnboundedRequestException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    /** Why the cost has no bound. */
    private final ArrayList<String> reasons;
    /** The HTTP status of the server, or 0. */
    private final int status;
    /** The error code of the server, if it was asked. */
    private final @Nullable String code;

    /**
     * Creates an exception for a request that the SDK refused by itself.
     *
     * @param reasons why there is no admissible bound
     */
    public UnboundedRequestException(List<String> reasons) {
        this(reasons, 0, null);
    }

    /**
     * Creates an exception.
     *
     * @param reasons why there is no admissible bound
     * @param status the HTTP status of the server, or 0 if it was not asked
     * @param code the error code of the server, or null if it was not asked
     */
    public UnboundedRequestException(List<String> reasons, int status, @Nullable String code) {
        super("the request has no admissible bound: " + String.join("; ", reasons));
        this.reasons = new ArrayList<>(reasons);
        this.status = status;
        this.code = code;
    }

    /**
     * Returns why there is no admissible bound.
     *
     * @return the reasons
     */
    public List<String> reasons() {
        return List.copyOf(reasons);
    }

    /**
     * Returns the HTTP status, as {@code AdmissionRejectedException} does.
     *
     * @return the status of the server, or 0 if the SDK refused the request without asking it
     */
    public int status() {
        return status;
    }

    /**
     * Returns the server's error code.
     *
     * @return a code such as {@code unbounded_request}, or null if the server was not asked
     */
    public @Nullable String code() {
        return code;
    }
}
