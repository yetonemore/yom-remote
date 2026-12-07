package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.util.Arrays;

import org.junit.Test;

public final class PinHasherTest {
    @Test
    public void acceptsFourToEightDigitsOnly() {
        assertTrue(PinHasher.validPin("1234"));
        assertTrue(PinHasher.validPin("12345678"));
        assertFalse(PinHasher.validPin("123"));
        assertFalse(PinHasher.validPin("123456789"));
        assertFalse(PinHasher.validPin("12a4"));
        assertFalse(PinHasher.validPin("12 4"));
        assertFalse(PinHasher.validPin(""));
        assertFalse(PinHasher.validPin(null));
    }

    @Test
    public void sameSaltAndPinMatchAndAWrongPinDoesNot() {
        byte[] salt = new byte[PinHasher.SALT_BYTES];
        salt[0] = 7;
        PinHasher.Secret secret = PinHasher.hash("482913", 1_000, salt);
        PinHasher.Secret again = PinHasher.hash("482913", 1_000, salt);
        assertTrue(Arrays.equals(secret.hash, again.hash));
        assertTrue(PinHasher.verify("482913", secret));
        assertFalse(PinHasher.verify("482914", secret));
        assertFalse(PinHasher.verify("48291", secret));
        assertFalse(PinHasher.verify(null, secret));
        assertFalse(PinHasher.verify("482913", null));
    }

    @Test
    public void iterationsAndSaltChangeTheHash() {
        byte[] salt = new byte[PinHasher.SALT_BYTES];
        salt[1] = 3;
        byte[] otherSalt = salt.clone();
        otherSalt[2] = 9;
        byte[] first = PinHasher.hash("1234", 800, salt).hash;
        byte[] second = PinHasher.hash("1234", 801, salt).hash;
        byte[] third = PinHasher.hash("1234", 800, otherSalt).hash;
        assertFalse(Arrays.equals(first, second));
        assertFalse(Arrays.equals(first, third));
    }

    @Test
    public void storedRecordDoesNotContainThePin() {
        PinHasher.Secret secret = PinHasher.hash("90817265", 500, null);
        String encoded = AppLockRecord.encode(
                new AppLockGate.Config(true, false, AppLockGate.Timeout.MIN_1, true),
                secret,
                0,
                0L);
        assertFalse(encoded.contains("90817265"));
        assertEquals("PinHasher.Secret", secret.toString());
        AppLockRecord.Decoded decoded = AppLockRecord.decode(encoded);
        assertTrue(PinHasher.verify("90817265", decoded.secret));
        assertFalse(PinHasher.verify("90817264", decoded.secret));
    }

    @Test
    public void badPinIsRejectedWithoutEchoingIt() {
        try {
            PinHasher.hash("nope", 100, null);
            fail("expected rejection");
        } catch (IllegalArgumentException ex) {
            assertFalse(ex.getMessage().contains("nope"));
        }
    }

    @Test
    public void defaultIterationsStayInsideTheCap() {
        assertTrue(PinHasher.DEFAULT_ITERATIONS > 100_000);
        assertTrue(PinHasher.DEFAULT_ITERATIONS <= PinHasher.MAX_ITERATIONS);
        assertNotEquals(0, PinHasher.DEFAULT_ITERATIONS);
    }
}
