package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Base64;
import org.junit.Test;

public final class AccessTransferTest {
    private static final String CLI = "https://gateway.example.com/cdn-cgi/access/cli"
            + "?aud=aud1&close_interstitial=true&edge_token_transfer=true"
            + "&redirect_url=https%3A%2F%2Fgateway.example.com%2F%3Faud%3Daud1%26token%3Dtok%253D"
            + "&send_org_token=true&token=tok%3D";

    @Test
    public void cliUrlMatchesCloudflaredTransfer() {
        String url = AccessTransfer.buildCliUrl(EndpointStore.YOMG_URL, "aud1", "tok=", true);
        assertEquals(CLI, url);
        assertTrue(url.contains("/cdn-cgi/access/cli"));
        assertTrue(url.contains("edge_token_transfer=true"));
        assertTrue(url.contains("send_org_token=true"));
        assertTrue(url.contains("aud=aud1"));
        assertFalse(url.contains("tok="));
    }

    @Test
    public void cliUrlCarriesOnlyThePublicToken() {
        AccessBox box = AccessBox.generate();
        String url = AccessTransfer.buildCliUrl(EndpointStore.YOMG_URL, "aud1", box.publicToken(), true);
        assertTrue(url.contains("token=" + box.publicToken().replace("=", "%3D")));
        assertEquals(44, box.publicToken().length());
        assertTrue(box.publicToken().endsWith("="));
        assertEquals(
                "https://login.cloudflareaccess.org/transfer/" + box.publicToken(),
                AccessTransfer.pollUrl(box.publicToken()));
    }

    @Test
    public void pollUrlKeepsThePublicToken() {
        assertEquals(
                "https://login.cloudflareaccess.org/transfer/tok=",
                AccessTransfer.pollUrl("tok="));
    }

    @Test
    public void metadataAudienceRequiresThisHost() {
        String aud = "34e393c9f9ae1b12dbf0dff51c7a1c7c6de483f2e864323d1098cc38a2d54db0";
        String jwt = unsignedJwt(
                "{\"type\":\"match\",\"hostname\":\"gateway.example.com\","
                        + "\"auth_domain\":\"example-team.cloudflareaccess.com\",\"aud\":\""
                        + aud
                        + "\"}");
        assertEquals(aud, AccessTransfer.audienceFromMetadata(jwt, "gateway.example.com"));
        String wrongHost = unsignedJwt(
                "{\"type\":\"match\",\"hostname\":\"other.example.test\","
                        + "\"auth_domain\":\"example-team.cloudflareaccess.com\",\"aud\":\""
                        + aud
                        + "\"}");
        assertNull(AccessTransfer.audienceFromMetadata(wrongHost, "gateway.example.com"));
    }

    @Test
    public void boxRoundTripAndCookie() {
        AccessBox sender = AccessBox.generate();
        AccessBox recipient = AccessBox.generate();
        byte[] nonce = new byte[24];
        Arrays.fill(nonce, (byte) 7);
        byte[] message = "{\"app_token\":\"aaa.bbb.ccc\"}".getBytes(StandardCharsets.UTF_8);
        byte[] sealed = sender.seal(message, nonce, recipient.publicToken());
        assertNotNull(sealed);
        byte[] opened = recipient.open(sealed, sender.publicToken());
        assertNotNull(opened);
        assertEquals("{\"app_token\":\"aaa.bbb.ccc\"}", new String(opened, StandardCharsets.UTF_8));
        assertEquals("aaa.bbb.ccc", AccessTransfer.appTokenFromTransfer(new String(opened, StandardCharsets.UTF_8)));
        assertEquals(
                "CF_Authorization=aaa.bbb.ccc; Path=/; Secure; HttpOnly; SameSite=None",
                AccessTransfer.authorizationCookie("aaa.bbb.ccc"));
        try {
            AccessTransfer.authorizationCookie("aaa.bbb.ccc;evil");
            assertTrue("semicolon token must be rejected", false);
        } catch (IllegalArgumentException expected) {
            assertNotNull(expected.getMessage());
        }
    }

    @Test
    public void loginPageIsTheOnlyHandoff() {
        assertTrue(AccessTransfer.isAccessLoginPage(
                "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET"));
        assertFalse(AccessTransfer.isAccessLoginPage("https://gateway.example.com/cdn-cgi/access/cli?aud=1"));
        assertFalse(AccessTransfer.isAccessLoginPage("https://dash.cloudflare.com/login"));
        assertFalse(AccessTransfer.isAccessLoginPage("https://oidc.iam.cfapi.net/api/v1/sso/init"));
    }

    private static String unsignedJwt(String payloadJson) {
        Base64.Encoder encoder = Base64.getUrlEncoder().withoutPadding();
        String header = encoder.encodeToString("{\"alg\":\"none\"}".getBytes(StandardCharsets.UTF_8));
        String payload = encoder.encodeToString(payloadJson.getBytes(StandardCharsets.UTF_8));
        return header + "." + payload + ".x";
    }
}
