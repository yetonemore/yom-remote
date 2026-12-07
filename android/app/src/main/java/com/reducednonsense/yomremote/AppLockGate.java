package com.reducednonsense.yomremote;

/**
 * Local app-lock rules. No Android types, so the JVM unit tests can run them.
 *
 * <p>The lock is on by a cold start and after the app has been in the
 * background longer than the saved timeout. "Immediately" locks on any
 * return from the background. A page load or a pairing success removes the
 * lock only after the person chose Forgot PIN and biometric was not enrolled.
 */
final class AppLockGate {
    private AppLockGate() {}

    enum Timeout {
        IMMEDIATE("immediate", 0L, "Immediately"),
        MIN_1("1", 60_000L, "1 minute"),
        MIN_5("5", 300_000L, "5 minutes"),
        MIN_15("15", 900_000L, "15 minutes");

        final String stored;
        final long millis;
        final String label;

        Timeout(String stored, long millis, String label) {
            this.stored = stored;
            this.millis = millis;
            this.label = label;
        }

        static Timeout parse(String stored) {
            if (stored == null) return MIN_1;
            for (Timeout timeout : values()) {
                if (timeout.stored.equals(stored)) return timeout;
            }
            return MIN_1;
        }
    }

    enum Recovery {
        NONE,
        BIOMETRIC,
        AWAITING_SIGN_IN
    }

    static final class Config {
        final boolean enabled;
        final boolean biometric;
        final Timeout timeout;
        final boolean hasPin;

        Config(boolean enabled, boolean biometric, Timeout timeout, boolean hasPin) {
            this.enabled = enabled;
            this.biometric = biometric;
            this.timeout = timeout == null ? Timeout.MIN_1 : timeout;
            this.hasPin = hasPin;
        }

        static Config off() {
            return new Config(false, false, Timeout.MIN_1, false);
        }

        boolean armed() {
            return enabled && (biometric || hasPin);
        }
    }

    static final class State {
        final boolean locked;
        final Long backgroundAtMs;
        final int pinFailures;
        final long pinLockedUntilMs;
        final String pendingMachine;
        final String pendingPath;
        final Recovery recovery;
        final boolean sawAccess;
        final boolean unreadable;
        final boolean cleared;

        State(
                boolean locked,
                Long backgroundAtMs,
                int pinFailures,
                long pinLockedUntilMs,
                String pendingMachine,
                String pendingPath,
                Recovery recovery,
                boolean sawAccess,
                boolean unreadable,
                boolean cleared) {
            this.locked = locked;
            this.backgroundAtMs = backgroundAtMs;
            this.pinFailures = pinFailures;
            this.pinLockedUntilMs = pinLockedUntilMs;
            this.pendingMachine = pendingMachine;
            this.pendingPath = pendingPath;
            this.recovery = recovery == null ? Recovery.NONE : recovery;
            this.sawAccess = sawAccess;
            this.unreadable = unreadable;
            this.cleared = cleared;
        }

        State copy(
                boolean locked,
                Long backgroundAtMs,
                int pinFailures,
                long pinLockedUntilMs,
                String pendingMachine,
                String pendingPath,
                Recovery recovery,
                boolean sawAccess,
                boolean unreadable,
                boolean cleared) {
            return new State(
                    locked,
                    backgroundAtMs,
                    pinFailures,
                    pinLockedUntilMs,
                    pendingMachine,
                    pendingPath,
                    recovery,
                    sawAccess,
                    unreadable,
                    cleared);
        }
    }

    static final class Attempt {
        final boolean accepted;
        final State state;
        final long waitMs;

        Attempt(boolean accepted, State state, long waitMs) {
            this.accepted = accepted;
            this.state = state;
            this.waitMs = waitMs;
        }

        @Override
        public String toString() {
            return accepted ? "accepted" : "rejected";
        }
    }

    static String rejection(Config config) {
        if (config == null || !config.enabled) return null;
        if (!config.biometric && !config.hasPin) {
            return "Turn on biometric or set a 4-8 digit PIN.";
        }
        return null;
    }

    static State coldStart(Config config, int failures, long lockedUntilMs) {
        if (config != null && config.armed()) {
            return new State(
                    true,
                    null,
                    Math.max(0, failures),
                    Math.max(0, lockedUntilMs),
                    null,
                    null,
                    Recovery.NONE,
                    false,
                    false,
                    false);
        }
        return new State(false, null, 0, 0L, null, null, Recovery.NONE, false, false, false);
    }

    static State unreadableColdStart() {
        return new State(true, null, 0, 0L, null, null, Recovery.NONE, false, true, false);
    }

    static State onBackground(State state, long nowMs) {
        if (state == null || state.locked || state.unreadable) return state;
        return state.copy(
                false,
                nowMs,
                state.pinFailures,
                state.pinLockedUntilMs,
                state.pendingMachine,
                state.pendingPath,
                state.recovery,
                state.sawAccess,
                false,
                false);
    }

    static State onForeground(State state, Config config, long nowMs) {
        if (state == null) return coldStart(config, 0, 0L);
        if (state.unreadable) return state.locked ? state : unreadableColdStart();
        if (config == null || !config.armed()) {
            if (!state.locked && state.backgroundAtMs == null) return state;
            return unlock(state);
        }
        if (state.locked) return state;
        if (state.backgroundAtMs == null) return state;
        long elapsed = nowMs - state.backgroundAtMs;
        boolean due = config.timeout == Timeout.IMMEDIATE || elapsed > config.timeout.millis;
        if (!due) {
            return state.copy(
                    false,
                    null,
                    state.pinFailures,
                    state.pinLockedUntilMs,
                    state.pendingMachine,
                    state.pendingPath,
                    state.recovery,
                    state.sawAccess,
                    false,
                    false);
        }
        return state.copy(
                true,
                null,
                state.pinFailures,
                state.pinLockedUntilMs,
                state.pendingMachine,
                state.pendingPath,
                Recovery.NONE,
                false,
                false,
                false);
    }

    /** A notification tap while locked waits here. It does not open the chat yet. */
    static State rememberClosedTarget(State state, String machineId, String path) {
        if (state == null || !state.locked) return state;
        if (machineId == null || machineId.isBlank() || path == null || path.isBlank()) return state;
        return state.copy(
                true,
                state.backgroundAtMs,
                state.pinFailures,
                state.pinLockedUntilMs,
                machineId,
                path,
                state.recovery,
                state.sawAccess,
                state.unreadable,
                state.cleared);
    }

    static State dropPending(State state) {
        if (state == null) return null;
        return state.copy(
                state.locked,
                state.backgroundAtMs,
                state.pinFailures,
                state.pinLockedUntilMs,
                null,
                null,
                state.recovery,
                state.sawAccess,
                state.unreadable,
                state.cleared);
    }

    static State unlock(State state) {
        return new State(
                false,
                null,
                0,
                0L,
                state == null ? null : state.pendingMachine,
                state == null ? null : state.pendingPath,
                Recovery.NONE,
                false,
                false,
                false);
    }

    /** Removes the saved lock. The caller deletes the stored PIN hash. */
    static State clear(State state) {
        return new State(
                false,
                null,
                0,
                0L,
                state == null ? null : state.pendingMachine,
                state == null ? null : state.pendingPath,
                Recovery.NONE,
                false,
                false,
                true);
    }

    static Attempt submitPin(State state, String pin, PinHasher.Secret secret, long nowMs) {
        if (state == null || !state.locked || state.unreadable) {
            return new Attempt(false, state, 0L);
        }
        long wait = PinBackoff.remaining(state.pinLockedUntilMs, nowMs);
        if (wait > 0L) {
            return new Attempt(false, state, wait);
        }
        return applyPinResult(state, PinHasher.verify(pin, secret), nowMs);
    }

    /**
     * Apply a PIN check that already ran off the main thread. Backoff is
     * unchanged: a wait still blocks even a correct PIN, and a miss still
     * increments failures from the current state.
     */
    static Attempt applyPinResult(State state, boolean verified, long nowMs) {
        if (state == null || !state.locked || state.unreadable) {
            return new Attempt(false, state, 0L);
        }
        long wait = PinBackoff.remaining(state.pinLockedUntilMs, nowMs);
        if (wait > 0L) {
            return new Attempt(false, state, wait);
        }
        if (verified) {
            return new Attempt(true, unlock(state), 0L);
        }
        PinBackoff.Next next = PinBackoff.fail(state.pinFailures, nowMs);
        State failed = state.copy(
                true,
                null,
                next.failures,
                next.lockedUntilMs,
                state.pendingMachine,
                state.pendingPath,
                state.recovery,
                state.sawAccess,
                false,
                false);
        return new Attempt(false, failed, next.delayMs);
    }

    static State forgotPin(State state, boolean biometricEnrolled) {
        if (state == null || !state.locked) return state;
        Recovery recovery = biometricEnrolled ? Recovery.BIOMETRIC : Recovery.AWAITING_SIGN_IN;
        return state.copy(
                true,
                state.backgroundAtMs,
                state.pinFailures,
                state.pinLockedUntilMs,
                state.pendingMachine,
                state.pendingPath,
                recovery,
                false,
                state.unreadable,
                false);
    }

    /**
     * A YOMG page removes the lock only after this recovery has already seen
     * an access sign-in page. An already signed-in page does not.
     */
    static State observeRecoveryNavigation(State state, boolean accessPage, boolean appPage) {
        if (state == null || state.recovery != Recovery.AWAITING_SIGN_IN) return state;
        State next = state;
        if (accessPage) {
            next = state.copy(
                    true,
                    state.backgroundAtMs,
                    state.pinFailures,
                    state.pinLockedUntilMs,
                    state.pendingMachine,
                    state.pendingPath,
                    Recovery.AWAITING_SIGN_IN,
                    true,
                    state.unreadable,
                    false);
        }
        if (appPage && !accessPage && next.sawAccess) {
            return clear(next);
        }
        return next;
    }

    /** Pairing removes the lock only while Forgot PIN is waiting for a sign-in. */
    static State observePairingSuccess(State state) {
        if (state == null || state.recovery != Recovery.AWAITING_SIGN_IN) return state;
        return clear(state);
    }
}
