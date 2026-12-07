package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class EndpointUrlsTest {
    @Test
    public void normalizesEditableMachineUrls() {
        assertEquals("https://127.0.0.3", EndpointUrls.normalize(" 127.0.0.3/ "));
        assertEquals("http://127.0.0.2:8765", EndpointUrls.normalize("http://127.0.0.2:8765/"));
        assertEquals("https://server.example.test/yomr", EndpointUrls.normalize("https://server.example.test/yomr/"));
    }

    @Test
    public void rejectsCredentialsAndNonWebSchemes() {
        assertThrows(IllegalArgumentException.class, () -> EndpointUrls.normalize("file:///tmp/yomr"));
        assertThrows(IllegalArgumentException.class, () -> EndpointUrls.normalize("https://token@example.test"));
        assertThrows(IllegalArgumentException.class, () -> EndpointUrls.normalize("https://example.test/?token=secret"));
    }

    @Test
    public void comparesOriginsIncludingEffectivePorts() {
        assertTrue(EndpointUrls.sameOrigin("https://server.test/c/1", "https://SERVER.test:443/"));
        assertFalse(EndpointUrls.sameOrigin("https://server.test", "https://server.test:8443"));
        assertFalse(EndpointUrls.sameOrigin("http://server.test", "https://server.test"));
    }

    @Test
    public void healthProbeTargetsOriginRoot() {
        assertEquals("https://server.test:8443/health", EndpointUrls.healthUrl("https://server.test:8443/yomr"));
    }

    @Test
    public void loopbackDevUrlIsCleartextHttp() {
        assertEquals(
                "http://127.0.0.3:8765",
                EndpointUrls.normalize("http://127.0.0.3:8765/"));
        assertFalse(EndpointUrls.sameOrigin(
                "http://127.0.0.3:8765", "https://127.0.0.3"));
    }

    @Test
    public void laptopPlaceholderUsesHttps() {
        assertEquals(
                "https://laptop.example.net",
                EndpointUrls.normalize("https://laptop.example.net/"));
        assertTrue(EndpointUrls.sameOrigin(
                "https://laptop.example.net/c/1",
                EndpointStore.LAPTOP_URL));
    }

    @Test
    public void laptopLocalPlaceholderUsesHttps() {
        assertEquals(
                "https://laptop.localhost",
                EndpointUrls.normalize("https://laptop.localhost/"));
        assertTrue(EndpointUrls.sameOrigin(
                "https://laptop.localhost/c/1",
                EndpointStore.LAPTOP_LAN_URL));
        assertFalse(EndpointUrls.sameOrigin(
                EndpointStore.LAPTOP_LAN_URL, EndpointStore.LAPTOP_URL));
    }
}
