package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class PairingResultTest {
    @Test
    public void parsesSuccessfulPairingJsonAndCookie() {
        PairingResult result = PairingResult.parse(
                200,
                "{\"ok\":true,\"machine\":\"Workstation\",\"token\":\"dev-token\",\"token_type\":\"device\"}",
                "ab_session=cookie-value; HttpOnly; Path=/; Max-Age=315360000");
        assertTrue(result.ok);
        assertTrue(result.pairingSupported);
        assertEquals("dev-token", result.token);
        assertEquals("cookie-value", result.cookie);
    }

    @Test
    public void treatsHtmlLoginAsUnsupportedPairing() {
        PairingResult result = PairingResult.parse(
                200,
                "<!DOCTYPE html><html><body>Enter access token</body></html>",
                "");
        assertFalse(result.ok);
        assertFalse(result.pairingSupported);
    }

    @Test
    public void rejectsInvalidCode() {
        PairingResult result = PairingResult.parse(401, "{\"error\":\"invalid pairing code\"}", "");
        assertFalse(result.ok);
        assertTrue(result.unauthorized);
        assertEquals("invalid pairing code", result.error);
    }

    @Test
    public void extractsAuthUrlsFromMachineOrigin() {
        assertEquals("https://127.0.0.3/pair", EndpointUrls.pairUrl("https://127.0.0.3/yomr"));
        assertEquals("http://127.0.0.2:8765/auth", EndpointUrls.authUrl("http://127.0.0.2:8765"));
    }

    @Test
    public void classifiesRejectedPinAndSavedCredential() {
        PairingResult pin = PairingResult.parse(401, "{\"error\":\"invalid pairing code\"}", "");
        assertEquals(PairingResult.Kind.REJECTED_PIN, pin.kind);
        assertFalse(pin.offerEditAddress);

        PairingResult saved = PairingResult.parseLogin(401, "{\"error\":\"invalid token\"}", "");
        assertEquals(PairingResult.Kind.REJECTED_CREDENTIAL, saved.kind);
        assertTrue(saved.unauthorized);
    }

    @Test
    public void classifiesTlsVersusUnreachable() {
        PairingResult tls = PairingResult.fromThrowable(
                new javax.net.ssl.SSLHandshakeException("trust anchor"));
        assertEquals(PairingResult.Kind.TLS, tls.kind);
        assertTrue(tls.offerEditAddress);
        assertTrue(tls.error.toLowerCase().contains("certificate"));

        PairingResult down = PairingResult.fromThrowable(new java.net.SocketTimeoutException("timeout"));
        assertEquals(PairingResult.Kind.UNREACHABLE, down.kind);
        assertTrue(down.offerEditAddress);
    }

    @Test
    public void doesNotTreatKeepingHttpsAsASilentDowngrade() {
        assertFalse(EndpointUrls.silentlyDowngradesHttps(
                "https://127.0.0.3", "https://127.0.0.3"));
        assertTrue(EndpointUrls.silentlyDowngradesHttps(
                "https://127.0.0.3", "http://127.0.0.3"));
    }
}
