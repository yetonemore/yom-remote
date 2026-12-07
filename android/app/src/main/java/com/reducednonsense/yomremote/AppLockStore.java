package com.reducednonsense.yomremote;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * The lock record, encrypted with an Android Keystore AES key.
 * Plaintext preferences are never written. The PIN is not in the record.
 */
final class AppLockStore {
    private static final String PREFS = "app_lock";
    private static final String KEY_RECORD = "record";
    private static final String KEY_ALIAS = "yomr_app_lock";
    private static final int GCM_TAG_BITS = 128;

    private final SharedPreferences preferences;

    AppLockStore(Context context) {
        preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static final class Loaded {
        final AppLockGate.Config config;
        final PinHasher.Secret secret;
        final int failures;
        final long lockedUntilMs;
        final boolean unreadable;

        Loaded(
                AppLockGate.Config config,
                PinHasher.Secret secret,
                int failures,
                long lockedUntilMs,
                boolean unreadable) {
            this.config = config;
            this.secret = secret;
            this.failures = failures;
            this.lockedUntilMs = lockedUntilMs;
            this.unreadable = unreadable;
        }

        static Loaded absent() {
            return new Loaded(AppLockGate.Config.off(), null, 0, 0L, false);
        }

        static Loaded unreadable() {
            return new Loaded(AppLockGate.Config.off(), null, 0, 0L, true);
        }
    }

    Loaded load() {
        String packed = preferences.getString(KEY_RECORD, null);
        if (packed == null || packed.isEmpty()) return Loaded.absent();
        try {
            AppLockRecord.Decoded decoded = AppLockRecord.decode(decrypt(packed));
            if (decoded == null) return Loaded.unreadable();
            return new Loaded(decoded.config, decoded.secret, decoded.failures, decoded.lockedUntilMs, false);
        } catch (Exception ignored) {
            return Loaded.unreadable();
        }
    }

    void save(AppLockGate.Config config, PinHasher.Secret secret, int failures, long lockedUntilMs) {
        try {
            String encoded = AppLockRecord.encode(config, secret, failures, lockedUntilMs);
            preferences.edit().putString(KEY_RECORD, encrypt(encoded)).apply();
        } catch (Exception ignored) {
            // Never fall back to plaintext storage.
        }
    }

    void clear() {
        try {
            String encoded = AppLockRecord.encode(AppLockGate.Config.off(), null, 0, 0L);
            preferences.edit().putString(KEY_RECORD, encrypt(encoded)).apply();
        } catch (Exception ignored) {
            preferences.edit().remove(KEY_RECORD).apply();
        }
    }

    private static String encrypt(String plaintext) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey());
        byte[] iv = cipher.getIV();
        byte[] ciphertext = cipher.doFinal(plaintext.getBytes(StandardCharsets.UTF_8));
        ByteBuffer buffer = ByteBuffer.allocate(1 + iv.length + ciphertext.length);
        buffer.put((byte) iv.length);
        buffer.put(iv);
        buffer.put(ciphertext);
        return Base64.encodeToString(buffer.array(), Base64.NO_WRAP);
    }

    private static String decrypt(String packed) throws Exception {
        byte[] all = Base64.decode(packed, Base64.NO_WRAP);
        if (all.length < 13) throw new IllegalArgumentException("truncated");
        int ivLength = all[0] & 0xff;
        if (ivLength < 12 || 1 + ivLength >= all.length) throw new IllegalArgumentException("bad iv");
        byte[] iv = new byte[ivLength];
        System.arraycopy(all, 1, iv, 0, ivLength);
        byte[] ciphertext = new byte[all.length - 1 - ivLength];
        System.arraycopy(all, 1 + ivLength, ciphertext, 0, ciphertext.length);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), new GCMParameterSpec(GCM_TAG_BITS, iv));
        return new String(cipher.doFinal(ciphertext), StandardCharsets.UTF_8);
    }

    private static SecretKey getOrCreateKey() throws Exception {
        KeyStore keyStore = KeyStore.getInstance("AndroidKeyStore");
        keyStore.load(null);
        if (keyStore.containsAlias(KEY_ALIAS)) {
            KeyStore.SecretKeyEntry entry = (KeyStore.SecretKeyEntry) keyStore.getEntry(KEY_ALIAS, null);
            if (entry != null) return entry.getSecretKey();
        }
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true)
                .build());
        return generator.generateKey();
    }
}
