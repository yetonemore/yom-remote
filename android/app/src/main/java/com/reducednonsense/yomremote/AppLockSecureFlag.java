package com.reducednonsense.yomremote;

/**
 * Window FLAG_SECURE policy for the local app lock.
 *
 * <p>While the lock is armed, FLAG_SECURE stays on the window at all times.
 * Recents cannot capture chat, and screenshots are blocked for the whole
 * time the lock is on — including while the app is unlocked in the
 * foreground. The settings sheet also holds the flag while a PIN is being
 * entered, even before the lock is armed.
 */
final class AppLockSecureFlag {
    private AppLockSecureFlag() {}

    enum Phase {
        DISARMED,
        SETTINGS,
        ARMED_FOREGROUND,
        ARMED_BACKGROUND,
        ARMED_LOCKED
    }

    static Phase phase(
            AppLockGate.Config config,
            boolean settingsVisible,
            boolean inBackground,
            boolean locked) {
        if (config != null && config.armed()) {
            if (locked) return Phase.ARMED_LOCKED;
            if (inBackground) return Phase.ARMED_BACKGROUND;
            return Phase.ARMED_FOREGROUND;
        }
        if (settingsVisible) return Phase.SETTINGS;
        return Phase.DISARMED;
    }

    static boolean required(Phase phase) {
        return phase != null && phase != Phase.DISARMED;
    }

    static boolean required(AppLockGate.Config config, boolean settingsVisible) {
        return required(phase(config, settingsVisible, false, false));
    }

    static boolean required(
            AppLockGate.Config config,
            boolean settingsVisible,
            boolean inBackground,
            boolean locked) {
        return required(phase(config, settingsVisible, inBackground, locked));
    }
}
