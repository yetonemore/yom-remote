package com.reducednonsense.yomremote;

import java.util.Base64;

/**
 * Text form of the lock settings and the PIN hash. The PIN is not a field.
 */
final class AppLockRecord {
    private AppLockRecord() {}

    static final class Decoded {
        final AppLockGate.Config config;
        final PinHasher.Secret secret;
        final int failures;
        final long lockedUntilMs;

        Decoded(AppLockGate.Config config, PinHasher.Secret secret, int failures, long lockedUntilMs) {
            this.config = config;
            this.secret = secret;
            this.failures = failures;
            this.lockedUntilMs = lockedUntilMs;
        }
    }

    static String encode(
            AppLockGate.Config config,
            PinHasher.Secret secret,
            int failures,
            long lockedUntilMs) {
        AppLockGate.Config safe = config == null ? AppLockGate.Config.off() : config;
        boolean hasSecret = secret != null;
        StringBuilder out = new StringBuilder();
        out.append("v=1\n");
        out.append("e=").append(safe.enabled ? "1" : "0").append('\n');
        out.append("b=").append(safe.biometric ? "1" : "0").append('\n');
        out.append("t=").append(safe.timeout.stored).append('\n');
        out.append("f=").append(Math.max(0, failures)).append('\n');
        out.append("u=").append(Math.max(0L, lockedUntilMs)).append('\n');
        if (!hasSecret) {
            out.append("i=\n");
            out.append("s=\n");
            out.append("h=\n");
        } else {
            out.append("i=").append(secret.iterations).append('\n');
            out.append("s=").append(Base64.getEncoder().encodeToString(secret.salt)).append('\n');
            out.append("h=").append(Base64.getEncoder().encodeToString(secret.hash)).append('\n');
        }
        return out.toString();
    }

    static Decoded decode(String text) {
        if (text == null || text.isBlank()) return null;
        String version = null;
        String enabled = null;
        String biometric = null;
        String timeout = null;
        String failures = null;
        String until = null;
        String iterations = null;
        String salt = null;
        String hash = null;
        for (String line : text.split("\n", -1)) {
            int cut = line.indexOf('=');
            if (cut <= 0) continue;
            String key = line.substring(0, cut);
            String value = line.substring(cut + 1);
            switch (key) {
                case "v":
                    version = value;
                    break;
                case "e":
                    enabled = value;
                    break;
                case "b":
                    biometric = value;
                    break;
                case "t":
                    timeout = value;
                    break;
                case "f":
                    failures = value;
                    break;
                case "u":
                    until = value;
                    break;
                case "i":
                    iterations = value;
                    break;
                case "s":
                    salt = value;
                    break;
                case "h":
                    hash = value;
                    break;
                default:
                    break;
            }
        }
        if (!"1".equals(version)) return null;
        if (!"0".equals(enabled) && !"1".equals(enabled)) return null;
        if (!"0".equals(biometric) && !"1".equals(biometric)) return null;
        if (timeout == null || failures == null || until == null) return null;
        int failureCount;
        long lockedUntil;
        try {
            failureCount = Integer.parseInt(failures);
            lockedUntil = Long.parseLong(until);
        } catch (NumberFormatException ex) {
            return null;
        }
        if (failureCount < 0 || lockedUntil < 0L) return null;
        PinHasher.Secret secret = null;
        boolean saltEmpty = salt == null || salt.isEmpty();
        boolean hashEmpty = hash == null || hash.isEmpty();
        if (saltEmpty != hashEmpty) return null;
        if (!saltEmpty) {
            int rounds;
            try {
                rounds = Integer.parseInt(iterations == null ? "" : iterations);
            } catch (NumberFormatException ex) {
                return null;
            }
            if (rounds < 1 || rounds > PinHasher.MAX_ITERATIONS) return null;
            try {
                byte[] saltBytes = Base64.getDecoder().decode(salt);
                byte[] hashBytes = Base64.getDecoder().decode(hash);
                if (saltBytes.length != PinHasher.SALT_BYTES || hashBytes.length != PinHasher.HASH_BYTES) {
                    return null;
                }
                secret = new PinHasher.Secret(rounds, saltBytes, hashBytes);
            } catch (IllegalArgumentException ex) {
                return null;
            }
        }
        AppLockGate.Config config = new AppLockGate.Config(
                "1".equals(enabled),
                "1".equals(biometric),
                AppLockGate.Timeout.parse(timeout),
                secret != null);
        return new Decoded(config, secret, failureCount, lockedUntil);
    }
}
