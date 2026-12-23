package io.github.yazeedx0.usagegate;

/**
 * The server refused a request for good, for example because of a bad API key (401) or an
 * idempotency conflict (409).
 */
public final class AdmissionRejectedException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    /** The HTTP status. */
    private final int status;
    /** The error code of the server. */
    private final String code;
    /** The explanation of the server. */
    private final String detail;

    AdmissionRejectedException(int status, String code, String detail) {
        super("admission rejected (HTTP " + status + ", " + code + "): " + detail);
        this.status = status;
        this.code = code;
        this.detail = detail;
    }

    /**
     * Returns the HTTP status.
     *
     * @return the status; 200 if the answer could not be understood
     */
    public int status() {
        return status;
    }

    /**
     * Returns the server's error code.
     *
     * @return a code such as {@code unauthenticated}
     */
    public String code() {
        return code;
    }

    /**
     * Returns the server's message, without status and code.
     *
     * @return the message
     */
    public String detail() {
        return detail;
    }
}
