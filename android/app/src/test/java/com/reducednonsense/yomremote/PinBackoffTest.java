package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class PinBackoffTest {
    @Test
    public void firstFourMissesDoNotWait() {
        int failures = 0;
        for (int n = 1; n <= 4; n++) {
            PinBackoff.Next next = PinBackoff.fail(failures, 5_000L);
            failures = next.failures;
            assertEquals(n, failures);
            assertEquals(0L, next.delayMs);
            assertEquals(0L, next.lockedUntilMs);
        }
    }

    @Test
    public void fifthMissWaitsThirtySecondsAndThenDoubles() {
        PinBackoff.Next fifth = PinBackoff.fail(4, 10_000L);
        assertEquals(5, fifth.failures);
        assertEquals(30_000L, fifth.delayMs);
        assertEquals(40_000L, fifth.lockedUntilMs);

        PinBackoff.Next sixth = PinBackoff.fail(5, 40_000L);
        assertEquals(60_000L, sixth.delayMs);
        assertEquals(100_000L, sixth.lockedUntilMs);

        PinBackoff.Next seventh = PinBackoff.fail(6, 100_000L);
        assertEquals(120_000L, seventh.delayMs);
    }

    @Test
    public void waitRemainingDoesNotCountBeforeItStarts() {
        assertEquals(0L, PinBackoff.remaining(0L, 50L));
        assertEquals(0L, PinBackoff.remaining(50L, 50L));
        assertEquals(12L, PinBackoff.remaining(62L, 50L));
    }

    @Test
    public void doublingStopsAtOneDay() {
        PinBackoff.Next huge = PinBackoff.fail(80, 0L);
        assertTrue(huge.delayMs <= PinBackoff.MAX_DELAY_MS);
        assertEquals(PinBackoff.MAX_DELAY_MS, huge.delayMs);
    }
}
