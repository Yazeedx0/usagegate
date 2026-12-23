package io.github.yazeedx0.usagegate.usage;

import org.jspecify.annotations.Nullable;

/**
 * Collects the usage of one provider stream. It keeps counters and metadata only, never generated
 * content. It is not safe for concurrent use.
 *
 * <p>Create one with {@link Usage#stream}.
 */
public final class UsageStream {
    private final Collector collector;
    private @Nullable UsageReport report;

    UsageStream(Collector collector) {
        this.collector = collector;
    }

    /**
     * Adds one stream event. An event that cannot be read is counted, not fatal: the server then
     * takes the counters as lower bounds.
     *
     * @param event the event's JSON document
     */
    public void feed(byte[] event) {
        if (report == null) {
            collector.feed(event);
        }
    }

    /** Counts an event that could not be read at all, for example because it was too large. */
    public void drop() {
        if (report == null) {
            collector.drop();
        }
    }

    /**
     * Ends the stream. Later calls return the first result.
     *
     * @param interrupted whether the caller stopped reading, was cancelled or lost the connection
     * @return what the provider reported so far, and how the stream ended
     */
    public UsageReport finish(boolean interrupted) {
        if (report == null) {
            report = collector.end(interrupted);
        }
        return report;
    }
}
