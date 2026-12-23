package io.github.yazeedx0.usagegate.usage;

import io.github.yazeedx0.usagegate.UsageGateException;

/** Quantities that contradict each other, or that no billable dimension has. */
public final class InvalidUsageException extends UsageGateException {
    private static final long serialVersionUID = 1L;

    InvalidUsageException(String message) {
        super(message);
    }
}
