package com.reducednonsense.yomremote;

import android.os.Build;

import androidx.biometric.BiometricManager;
import androidx.biometric.BiometricPrompt;
import androidx.core.content.ContextCompat;
import androidx.fragment.app.FragmentActivity;

/**
 * Fingerprint or face, with the device PIN as the fallback the system shows.
 * API 30 and later ask for a strong biometric or the device credential.
 * API 26–29 cannot combine those, so they use the library's weak-or-device path.
 */
final class AppLockBiometric {
    private AppLockBiometric() {}

    interface Callback {
        void onSucceeded();

        void onFailedOrCanceled();
    }

    static int authenticators() {
        return authenticatorsForSdk(Build.VERSION.SDK_INT);
    }

    static int authenticatorsForSdk(int sdkInt) {
        if (sdkInt < Build.VERSION_CODES.R) {
            return BiometricManager.Authenticators.BIOMETRIC_WEAK
                    | BiometricManager.Authenticators.DEVICE_CREDENTIAL;
        }
        return BiometricManager.Authenticators.BIOMETRIC_STRONG
                | BiometricManager.Authenticators.DEVICE_CREDENTIAL;
    }

    static boolean enrolled(FragmentActivity activity) {
        if (activity == null) return false;
        try {
            int code = BiometricManager.from(activity).canAuthenticate(authenticators());
            return code == BiometricManager.BIOMETRIC_SUCCESS;
        } catch (RuntimeException ex) {
            return false;
        }
    }

    static void prompt(FragmentActivity activity, Callback callback) {
        if (activity == null || callback == null) return;
        try {
            BiometricPrompt prompt = new BiometricPrompt(
                    activity,
                    ContextCompat.getMainExecutor(activity),
                    new BiometricPrompt.AuthenticationCallback() {
                        @Override
                        public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult result) {
                            callback.onSucceeded();
                        }

                        @Override
                        public void onAuthenticationError(int errorCode, CharSequence errString) {
                            callback.onFailedOrCanceled();
                        }
                    });
            BiometricPrompt.PromptInfo info = new BiometricPrompt.PromptInfo.Builder()
                    .setTitle("Unlock Yom Remote")
                    .setSubtitle("Fingerprint, face, or device PIN")
                    .setConfirmationRequired(false)
                    .setAllowedAuthenticators(authenticators())
                    .build();
            prompt.authenticate(info);
        } catch (RuntimeException ex) {
            callback.onFailedOrCanceled();
        }
    }
}
