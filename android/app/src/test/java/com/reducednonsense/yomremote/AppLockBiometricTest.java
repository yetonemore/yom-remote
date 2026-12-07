package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;

import android.os.Build;

import androidx.biometric.BiometricManager;

import org.junit.Test;

public final class AppLockBiometricTest {
    private static final int WEAK_OR_DEVICE =
            BiometricManager.Authenticators.BIOMETRIC_WEAK
                    | BiometricManager.Authenticators.DEVICE_CREDENTIAL;
    private static final int STRONG_OR_DEVICE =
            BiometricManager.Authenticators.BIOMETRIC_STRONG
                    | BiometricManager.Authenticators.DEVICE_CREDENTIAL;

    @Test
    public void preRUsesWeakOrDeviceCredential() {
        assertEquals(WEAK_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.O));
        assertEquals(WEAK_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.O_MR1));
        assertEquals(WEAK_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.P));
        assertEquals(WEAK_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.Q));
        assertEquals(WEAK_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.R - 1));
    }

    @Test
    public void rAndLaterUseStrongOrDeviceCredential() {
        assertEquals(STRONG_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.R));
        assertEquals(STRONG_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.S));
        assertEquals(STRONG_OR_DEVICE, AppLockBiometric.authenticatorsForSdk(Build.VERSION_CODES.VANILLA_ICE_CREAM));
    }
}
