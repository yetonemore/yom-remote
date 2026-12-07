package com.reducednonsense.yomremote;

import com.iwebpp.crypto.TweetNacl;

import java.util.Arrays;
import java.util.Base64;

/**
 * NaCl box used by the Access transfer service.
 * The public token is a capability for one sign-in. The secret stays in memory.
 */
final class AccessBox {
    private final byte[] publicKey;
    private final byte[] secretKey;

    private AccessBox(byte[] publicKey, byte[] secretKey) {
        this.publicKey = publicKey;
        this.secretKey = secretKey;
    }

    static AccessBox generate() {
        TweetNacl.Box.KeyPair keys = TweetNacl.Box.keyPair();
        return new AccessBox(keys.getPublicKey(), keys.getSecretKey());
    }

    /** Base64url with padding, the same encoding as cloudflared's {@code PublicKey}. */
    String publicToken() {
        return Base64.getUrlEncoder().encodeToString(publicKey);
    }

    /**
     * {@code payload} is the 24-byte nonce followed by the box, which is how
     * the transfer service frames the body before base64.
     */
    byte[] open(byte[] payload, String senderPublicToken) {
        if (payload == null || payload.length <= TweetNacl.Box.nonceLength || senderPublicToken == null) {
            return null;
        }
        byte[] sender;
        try {
            sender = Base64.getUrlDecoder().decode(senderPublicToken);
        } catch (IllegalArgumentException error) {
            return null;
        }
        if (sender.length != TweetNacl.Box.publicKeyLength) return null;
        byte[] nonce = Arrays.copyOfRange(payload, 0, TweetNacl.Box.nonceLength);
        byte[] boxed = Arrays.copyOfRange(payload, TweetNacl.Box.nonceLength, payload.length);
        return new TweetNacl.Box(sender, secretKey).open(boxed, nonce);
    }

    byte[] seal(byte[] message, byte[] nonce, String recipientPublicToken) {
        byte[] recipient;
        try {
            recipient = Base64.getUrlDecoder().decode(recipientPublicToken);
        } catch (IllegalArgumentException error) {
            return null;
        }
        byte[] boxed = new TweetNacl.Box(recipient, secretKey).box(message, nonce);
        if (boxed == null) return null;
        byte[] framed = new byte[nonce.length + boxed.length];
        System.arraycopy(nonce, 0, framed, 0, nonce.length);
        System.arraycopy(boxed, 0, framed, nonce.length, boxed.length);
        return framed;
    }
}
