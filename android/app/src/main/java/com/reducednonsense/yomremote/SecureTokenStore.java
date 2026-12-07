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
 * Per-machine device tokens, encrypted with an Android Keystore AES key.
 * Preferences themselves are also excluded from backup in the manifest.
 */
final class SecureTokenStore {
    private static final String PREFS = "pairing_tokens";
    private static final String KEY_ALIAS = "yomr_device_tokens";
    private static final String PREFIX = "tok_";
    private static final int GCM_TAG_BITS = 128;

    private final SharedPreferences preferences;

    SecureTokenStore(Context context) {
        preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    String get(String endpointId) {
        String packed = preferences.getString(PREFIX + endpointId, null);
        if (packed == null || packed.isEmpty()) return "";
        try {
            return decrypt(packed);
        } catch (Exception ignored) {
            return "";
        }
    }

    void put(String endpointId, String token) {
        if (endpointId == null || token == null || token.isEmpty()) return;
        try {
            preferences.edit().putString(PREFIX + endpointId, encrypt(token)).apply();
        } catch (Exception ignored) {
            // Never fall back to plaintext storage.
        }
    }

    void remove(String endpointId) {
        if (endpointId == null) return;
        preferences.edit().remove(PREFIX + endpointId).apply();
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
