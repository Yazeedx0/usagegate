package io.github.yazeedx0.usagegate;

/**
 * The server is older than this SDK needs. Nothing was sent to the provider.
 *
 * <p>The SDK sends measurements and reported usage, and the server computes bounds and charges from
 * them. Upgrade the server first, then the SDKs.
 */
public final class IncompatibleServerException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    IncompatibleServerException(String contract) {
        super("the UsageGate server does not support the " + contract + " contract that this SDK uses. Upgrade the"
                + " server (it stays compatible with older SDKs), or use the SDK release that belongs to it");
    }
}
