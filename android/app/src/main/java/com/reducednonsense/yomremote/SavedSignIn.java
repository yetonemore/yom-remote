package com.reducednonsense.yomremote;

/**
 * What to do with a token already in the phone's secure store.
 * "Pair with …" is only for a bridge that rejected that token (401 or 403).
 * A blocked address or an unreachable machine keeps the token.
 */
final class SavedSignIn {
    final boolean connect;
    final boolean showPairing;
    final boolean dropSavedToken;
    final String message;

    private SavedSignIn(boolean connect, boolean showPairing, boolean dropSavedToken, String message) {
        this.connect = connect;
        this.showPairing = showPairing;
        this.dropSavedToken = dropSavedToken;
        this.message = message == null ? "" : message;
    }

    static SavedSignIn afterLogin(String machineName, PairingResult result) {
        if (result != null && result.ok) {
            return new SavedSignIn(true, false, false, "");
        }
        if (result != null && result.kind == PairingResult.Kind.REJECTED_CREDENTIAL) {
            String error = result.error == null || result.error.isEmpty()
                    ? "Saved sign-in was rejected. Pair again."
                    : result.error;
            return new SavedSignIn(false, true, true, error);
        }
        String name = displayName(machineName);
        StringBuilder text = new StringBuilder("Can't reach ").append(name).append('.');
        if (result != null && result.kind == PairingResult.Kind.TLS) {
            text.append(" The certificate was not trusted.");
        } else if (result != null && result.blockedByPhone()) {
            text.append(" The phone blocked this address.");
        } else {
            text.append(" The machine could not be reached.");
        }
        text.append(" The saved sign-in was kept.");
        return new SavedSignIn(false, false, false, text.toString());
    }

    /** Title for a failure screen. Not used when {@link #connect} is true. */
    static String title(String machineName, SavedSignIn decision) {
        String name = displayName(machineName);
        if (decision != null && decision.showPairing) {
            return "Pair with " + name;
        }
        return "Can't reach " + name;
    }

    private static String displayName(String machineName) {
        if (machineName == null || machineName.isBlank()) return "this machine";
        return machineName.trim();
    }
}
