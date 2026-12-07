package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class AppLockGateTest {
    private static AppLockGate.Config pinLock(AppLockGate.Timeout timeout) {
        return new AppLockGate.Config(true, false, timeout, true);
    }

    @Test
    public void offByDefaultAndAColdStartWithNoFactorStaysOpen() {
        AppLockGate.State off = AppLockGate.coldStart(AppLockGate.Config.off(), 0, 0L);
        assertFalse(off.locked);
        AppLockGate.Config empty = new AppLockGate.Config(true, false, AppLockGate.Timeout.MIN_1, false);
        assertFalse(AppLockGate.coldStart(empty, 0, 0L).locked);
        assertEquals("Turn on biometric or set a 4-8 digit PIN.", AppLockGate.rejection(empty));
        assertNull(AppLockGate.rejection(AppLockGate.Config.off()));
    }

    @Test
    public void coldStartLocksWhenAPinOrBiometricIsSet() {
        assertTrue(AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_15), 2, 99L).locked);
        assertEquals(2, AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_15), 2, 99L).pinFailures);
        AppLockGate.Config biometric = new AppLockGate.Config(true, true, AppLockGate.Timeout.MIN_1, false);
        assertTrue(AppLockGate.coldStart(biometric, 0, 0L).locked);
    }

    @Test
    public void backgroundUnderAMinuteStaysOpenAndPastItLocks() {
        AppLockGate.Config config = pinLock(AppLockGate.Timeout.MIN_1);
        AppLockGate.State open = AppLockGate.coldStart(AppLockGate.Config.off(), 0, 0L);
        AppLockGate.State backgrounded = AppLockGate.onBackground(open, 1_000L);
        AppLockGate.State backSoon = AppLockGate.onForeground(backgrounded, config, 1_000L + 60_000L);
        assertFalse(backSoon.locked);

        AppLockGate.State backLate = AppLockGate.onForeground(backgrounded, config, 1_000L + 60_001L);
        assertTrue(backLate.locked);
    }

    @Test
    public void fiveAndFifteenMinutesUseTheSameBoundary() {
        AppLockGate.State backgrounded = AppLockGate.onBackground(
                AppLockGate.coldStart(AppLockGate.Config.off(), 0, 0L), 0L);
        assertFalse(AppLockGate.onForeground(backgrounded, pinLock(AppLockGate.Timeout.MIN_5), 300_000L).locked);
        assertTrue(AppLockGate.onForeground(backgrounded, pinLock(AppLockGate.Timeout.MIN_5), 300_001L).locked);
        assertFalse(AppLockGate.onForeground(backgrounded, pinLock(AppLockGate.Timeout.MIN_15), 900_000L).locked);
        assertTrue(AppLockGate.onForeground(backgrounded, pinLock(AppLockGate.Timeout.MIN_15), 900_001L).locked);
    }

    @Test
    public void immediateLocksOnAnyReturnFromBackground() {
        AppLockGate.State backgrounded = AppLockGate.onBackground(
                AppLockGate.coldStart(AppLockGate.Config.off(), 0, 0L), 50L);
        AppLockGate.State back = AppLockGate.onForeground(
                backgrounded, pinLock(AppLockGate.Timeout.IMMEDIATE), 50L);
        assertTrue(back.locked);
    }

    @Test
    public void stayingLockedIgnoresALaterForeground() {
        AppLockGate.State locked = AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L);
        AppLockGate.State again = AppLockGate.onForeground(locked, pinLock(AppLockGate.Timeout.MIN_1), 9_000L);
        assertTrue(again.locked);
    }

    @Test
    public void notificationWhileLockedWaitsAndThenOpens() {
        AppLockGate.State locked = AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L);
        AppLockGate.State waiting = AppLockGate.rememberClosedTarget(locked, "server", "/c/abc");
        assertTrue(waiting.locked);
        assertEquals("server", waiting.pendingMachine);
        assertEquals("/c/abc", waiting.pendingPath);

        AppLockGate.State open = AppLockGate.coldStart(AppLockGate.Config.off(), 0, 0L);
        assertNull(AppLockGate.rememberClosedTarget(open, "server", "/c/abc").pendingMachine);

        AppLockGate.State unlocked = AppLockGate.unlock(waiting);
        assertFalse(unlocked.locked);
        assertEquals("/c/abc", unlocked.pendingPath);
        assertNull(AppLockGate.dropPending(unlocked).pendingPath);
    }

    @Test
    public void forgotPinUsesBiometricOrWaitsForSignInAndDoesNotUnlock() {
        AppLockGate.State locked = AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L);
        AppLockGate.State withBiometric = AppLockGate.forgotPin(locked, true);
        assertTrue(withBiometric.locked);
        assertEquals(AppLockGate.Recovery.BIOMETRIC, withBiometric.recovery);

        AppLockGate.State signIn = AppLockGate.forgotPin(locked, false);
        assertTrue(signIn.locked);
        assertEquals(AppLockGate.Recovery.AWAITING_SIGN_IN, signIn.recovery);
        assertFalse(signIn.cleared);
    }

    @Test
    public void anOrdinaryPageOrPairingDoesNotRemoveTheLock() {
        AppLockGate.State locked = AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L);
        AppLockGate.State page = AppLockGate.observeRecoveryNavigation(locked, false, true);
        assertTrue(page.locked);
        assertFalse(page.cleared);
        AppLockGate.State paired = AppLockGate.observePairingSuccess(locked);
        assertFalse(paired.cleared);
        assertTrue(paired.locked);
    }

    @Test
    public void alreadySignedInPageDoesNotClearAndAccessThenAppDoes() {
        AppLockGate.State waiting = AppLockGate.forgotPin(
                AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L), false);
        AppLockGate.State already = AppLockGate.observeRecoveryNavigation(waiting, false, true);
        assertTrue(already.locked);
        assertFalse(already.cleared);
        assertFalse(already.sawAccess);

        AppLockGate.State access = AppLockGate.observeRecoveryNavigation(waiting, true, false);
        assertTrue(access.sawAccess);
        assertTrue(access.locked);
        AppLockGate.State done = AppLockGate.observeRecoveryNavigation(access, false, true);
        assertTrue(done.cleared);
        assertFalse(done.locked);
    }

    @Test
    public void pairingDuringForgotPinClearsAndOtherwiseDoesNot() {
        AppLockGate.State waiting = AppLockGate.forgotPin(
                AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L), false);
        AppLockGate.State cleared = AppLockGate.observePairingSuccess(waiting);
        assertTrue(cleared.cleared);
        assertFalse(cleared.locked);

        AppLockGate.State biometric = AppLockGate.forgotPin(
                AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L), true);
        assertFalse(AppLockGate.observePairingSuccess(biometric).cleared);
        assertFalse(AppLockGate.observeRecoveryNavigation(biometric, true, true).cleared);
    }

    @Test
    public void pinUnlocksAndFiveWrongsThenWaitAndDouble() {
        byte[] salt = new byte[PinHasher.SALT_BYTES];
        salt[0] = 4;
        PinHasher.Secret secret = PinHasher.hash("1234", 300, salt);
        AppLockGate.State state = AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L);
        long now = 1_000_000L;
        for (int n = 1; n <= 4; n++) {
            AppLockGate.Attempt miss = AppLockGate.submitPin(state, "9999", secret, now);
            assertFalse(miss.accepted);
            assertEquals(0L, miss.waitMs);
            assertTrue(miss.state.locked);
            assertFalse(miss.toString().contains("9999"));
            state = miss.state;
        }
        AppLockGate.Attempt fifth = AppLockGate.submitPin(state, "0000", secret, now);
        assertEquals(30_000L, fifth.waitMs);
        assertEquals(5, fifth.state.pinFailures);
        AppLockGate.Attempt during = AppLockGate.submitPin(fifth.state, "0000", secret, now + 1_000L);
        assertEquals(5, during.state.pinFailures);
        assertTrue(during.waitMs > 0L);

        AppLockGate.Attempt sixth = AppLockGate.submitPin(fifth.state, "0000", secret, now + 30_000L);
        assertEquals(60_000L, sixth.waitMs);
        assertEquals(6, sixth.state.pinFailures);

        AppLockGate.Attempt good = AppLockGate.submitPin(sixth.state, "1234", secret, now + 90_000L);
        assertTrue(good.accepted);
        assertFalse(good.state.locked);
        assertEquals(0, good.state.pinFailures);
        assertFalse(good.toString().contains("1234"));
    }

    @Test
    public void applyPinResultKeepsBackoffAndIgnoresAHitDuringWait() {
        AppLockGate.State locked = AppLockGate.coldStart(pinLock(AppLockGate.Timeout.MIN_1), 0, 0L);
        long now = 2_000_000L;
        AppLockGate.State afterFour = locked;
        for (int n = 0; n < 4; n++) {
            afterFour = AppLockGate.applyPinResult(afterFour, false, now).state;
        }
        AppLockGate.Attempt fifth = AppLockGate.applyPinResult(afterFour, false, now);
        assertEquals(30_000L, fifth.waitMs);
        assertEquals(5, fifth.state.pinFailures);

        AppLockGate.Attempt duringWait = AppLockGate.applyPinResult(fifth.state, true, now + 1_000L);
        assertFalse(duringWait.accepted);
        assertTrue(duringWait.state.locked);
        assertEquals(5, duringWait.state.pinFailures);

        AppLockGate.Attempt afterWait = AppLockGate.applyPinResult(fifth.state, true, now + 30_000L);
        assertTrue(afterWait.accepted);
        assertFalse(afterWait.state.locked);
        assertEquals(0, afterWait.state.pinFailures);

        AppLockGate.Attempt miss = AppLockGate.applyPinResult(fifth.state, false, now + 30_000L);
        assertEquals(60_000L, miss.waitMs);
        assertEquals(6, miss.state.pinFailures);
    }

    @Test
    public void unreadableRecordStaysLockedUntilCleared() {
        AppLockGate.State stuck = AppLockGate.unreadableColdStart();
        assertTrue(stuck.locked);
        assertTrue(stuck.unreadable);
        AppLockGate.State still = AppLockGate.onForeground(stuck, AppLockGate.Config.off(), 10L);
        assertTrue(still.locked);
        AppLockGate.Attempt pin = AppLockGate.submitPin(stuck, "1234", null, 10L);
        assertFalse(pin.accepted);
        AppLockGate.State cleared = AppLockGate.clear(stuck);
        assertTrue(cleared.cleared);
        assertFalse(cleared.locked);
    }
}
