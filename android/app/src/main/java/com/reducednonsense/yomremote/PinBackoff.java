package com.reducednonsense.yomremote;

/**
 * Wrong-PIN delay. The first four misses try again at once. The fifth starts
 * a 30 second wait. Each miss after that doubles the wait, up to 24 hours.
 */
final class PinBackoff {
    static final int FREE_TRIES = 5;
    static final long BASE_DELAY_MS = 30_000L;
    static final long MAX_DELAY_MS = 24L * 60L * 60L * 1000L;

    private PinBackoff() {}

    static final class Next {
        final int failures;
        final long lockedUntilMs;
        final long delayMs;

        Next(int failures, long lockedUntilMs, long delayMs) {
            this.failures = failures;
            this.lockedUntilMs = lockedUntilMs;
            this.delayMs = delayMs;
        }
    }

    static Next fail(int previousFailures, long nowMs) {
        int failures = Math.max(0, previousFailures) + 1;
        if (failures < FREE_TRIES) {
            return new Next(failures, 0L, 0L);
        }
        int doublings = failures - FREE_TRIES;
        long delay = BASE_DELAY_MS;
        for (int i = 0; i < doublings; i++) {
            if (delay > MAX_DELAY_MS / 2L) {
                delay = MAX_DELAY_MS;
                break;
            }
            delay *= 2L;
        }
        return new Next(failures, nowMs + delay, delay);
    }

    static long remaining(long lockedUntilMs, long nowMs) {
        if (lockedUntilMs <= nowMs) return 0L;
        return lockedUntilMs - nowMs;
    }
}
