package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class AppLockSecureFlagTest {
    private static AppLockGate.Config pinLock() {
        return new AppLockGate.Config(true, false, AppLockGate.Timeout.MIN_1, true);
    }

    private static AppLockGate.Config biometricLock() {
        return new AppLockGate.Config(true, true, AppLockGate.Timeout.IMMEDIATE, false);
    }

    @Test
    public void disarmedLeavesTheFlagOff() {
        AppLockSecureFlag.Phase phase = AppLockSecureFlag.phase(
                AppLockGate.Config.off(), false, false, false);
        assertEquals(AppLockSecureFlag.Phase.DISARMED, phase);
        assertFalse(AppLockSecureFlag.required(phase));
        assertFalse(AppLockSecureFlag.required(AppLockGate.Config.off(), false));
        AppLockGate.Config enabledWithNoFactor =
                new AppLockGate.Config(true, false, AppLockGate.Timeout.MIN_1, false);
        assertFalse(enabledWithNoFactor.armed());
        assertFalse(AppLockSecureFlag.required(enabledWithNoFactor, false, true, false));
    }

    @Test
    public void settingsHoldsTheFlagWhileAPinIsEntered() {
        AppLockSecureFlag.Phase phase = AppLockSecureFlag.phase(
                AppLockGate.Config.off(), true, false, false);
        assertEquals(AppLockSecureFlag.Phase.SETTINGS, phase);
        assertTrue(AppLockSecureFlag.required(phase));
        assertTrue(AppLockSecureFlag.required(AppLockGate.Config.off(), true));
    }

    @Test
    public void armedKeepsTheFlagOnWhileUnlockedInTheForeground() {
        AppLockSecureFlag.Phase phase = AppLockSecureFlag.phase(pinLock(), false, false, false);
        assertEquals(AppLockSecureFlag.Phase.ARMED_FOREGROUND, phase);
        assertTrue(AppLockSecureFlag.required(phase));
        assertTrue(AppLockSecureFlag.required(pinLock(), false));
        assertTrue(AppLockSecureFlag.required(biometricLock(), false, false, false));
    }

    @Test
    public void armedKeepsTheFlagOnInTheBackgroundBeforeRecentsCaptures() {
        AppLockSecureFlag.Phase paused = AppLockSecureFlag.phase(pinLock(), false, true, false);
        assertEquals(AppLockSecureFlag.Phase.ARMED_BACKGROUND, paused);
        assertTrue(AppLockSecureFlag.required(paused));
        assertTrue(AppLockSecureFlag.required(pinLock(), false, true, false));
    }

    @Test
    public void armedKeepsTheFlagOnWhileTheCoverIsShowing() {
        AppLockSecureFlag.Phase locked = AppLockSecureFlag.phase(pinLock(), false, false, true);
        assertEquals(AppLockSecureFlag.Phase.ARMED_LOCKED, locked);
        assertTrue(AppLockSecureFlag.required(locked));
        assertTrue(AppLockSecureFlag.required(pinLock(), true, true, true));
    }

    @Test
    public void clearingTheLockDropsTheFlag() {
        AppLockGate.Config armed = pinLock();
        assertTrue(AppLockSecureFlag.required(armed, false, false, false));
        AppLockGate.Config cleared = AppLockGate.Config.off();
        AppLockSecureFlag.Phase after = AppLockSecureFlag.phase(cleared, false, false, false);
        assertEquals(AppLockSecureFlag.Phase.DISARMED, after);
        assertFalse(AppLockSecureFlag.required(after));
    }
}
