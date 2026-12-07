package com.reducednonsense.yomremote;

import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;

import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.PBEKeySpec;

/**
 * PBKDF2-HMAC-SHA256 for the app PIN. The PIN itself is never stored and
 * never put in an exception message.
 */
final class PinHasher {
    static final int DEFAULT_ITERATIONS = 210_000;
    static final int MAX_ITERATIONS = 1_000_000;
    static final int SALT_BYTES = 16;
    static final int HASH_BYTES = 32;

    private static final SecureRandom RANDOM = new SecureRandom();

    private PinHasher() {}

    static final class Secret {
        final int iterations;
        final byte[] salt;
        final byte[] hash;

        Secret(int iterations, byte[] salt, byte[] hash) {
            this.iterations = iterations;
            this.salt = salt;
            this.hash = hash;
        }

        @Override
        public String toString() {
            return "PinHasher.Secret";
        }
    }

    static boolean validPin(String pin) {
        if (pin == null) return false;
        int length = pin.length();
        if (length < 4 || length > 8) return false;
        for (int i = 0; i < length; i++) {
            char c = pin.charAt(i);
            if (c < '0' || c > '9') return false;
        }
        return true;
    }

    static Secret hash(String pin, int iterations, byte[] salt) {
        if (!validPin(pin)) {
            throw new IllegalArgumentException("PIN must be 4-8 digits");
        }
        if (iterations < 1 || iterations > MAX_ITERATIONS) {
            throw new IllegalArgumentException("iteration count");
        }
        byte[] used;
        if (salt == null) {
            used = new byte[SALT_BYTES];
            RANDOM.nextBytes(used);
        } else {
            if (salt.length != SALT_BYTES) {
                throw new IllegalArgumentException("salt");
            }
            used = salt.clone();
        }
        PBEKeySpec spec = new PBEKeySpec(pin.toCharArray(), used, iterations, HASH_BYTES * 8);
        try {
            SecretKeyFactory factory = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256");
            byte[] hashed = factory.generateSecret(spec).getEncoded();
            if (hashed == null || hashed.length != HASH_BYTES) {
                throw new IllegalStateException("PIN hash failed");
            }
            return new Secret(iterations, used, hashed.clone());
        } catch (GeneralSecurityException ex) {
            throw new IllegalStateException("PIN hash failed");
        } finally {
            spec.clearPassword();
        }
    }

    static boolean verify(String pin, Secret secret) {
        if (secret == null || !validPin(pin)) return false;
        if (secret.iterations < 1 || secret.iterations > MAX_ITERATIONS) return false;
        if (secret.salt == null || secret.salt.length != SALT_BYTES) return false;
        if (secret.hash == null || secret.hash.length != HASH_BYTES) return false;
        try {
            Secret got = hash(pin, secret.iterations, secret.salt);
            return MessageDigest.isEqual(got.hash, secret.hash);
        } catch (RuntimeException ex) {
            return false;
        }
    }
}
