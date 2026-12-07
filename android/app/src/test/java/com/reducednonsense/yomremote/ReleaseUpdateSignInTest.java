package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.net.UnknownServiceException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.LinkedHashSet;
import java.util.Set;
import javax.xml.parsers.DocumentBuilderFactory;
import org.junit.Test;
import org.w3c.dom.Element;
import org.w3c.dom.NodeList;

/** Network failures must not erase a saved token or bypass HTTPS. */
public final class ReleaseUpdateSignInTest {
    private static final Set<String> CLEARTEXT_HOSTS = Set.of();

    @Test
    public void blockedAddressKeepsTheTokenAndDoesNotShowPairing() {
        PairingResult blocked = PairingResult.fromThrowable(new UnknownServiceException(
                "CLEARTEXT communication to 10.9.9.9 not permitted by network security policy"));
        SavedSignIn decision = SavedSignIn.afterLogin("Server", blocked);

        assertFalse(decision.connect);
        assertFalse(decision.showPairing);
        assertFalse(decision.dropSavedToken);
        assertEquals("Can't reach Server", SavedSignIn.title("Server", decision));
        assertTrue(decision.message.contains("Can't reach Server"));
        assertTrue(decision.message.contains("saved sign-in was kept"));
        assertFalse(decision.message.contains("Pair with"));
        assertTrue(blocked.blockedByPhone());

        PairingResult down = PairingResult.fromThrowable(new java.net.ConnectException("connection refused"));
        SavedSignIn offline = SavedSignIn.afterLogin("Laptop", down);
        assertFalse(offline.showPairing);
        assertFalse(offline.dropSavedToken);
        assertEquals("Can't reach Laptop", SavedSignIn.title("Laptop", offline));
        assertTrue(offline.message.contains("saved sign-in was kept"));

        PairingResult tls = PairingResult.fromThrowable(new javax.net.ssl.SSLHandshakeException("trust anchor"));
        SavedSignIn untrusted = SavedSignIn.afterLogin("Server", tls);
        assertFalse(untrusted.showPairing);
        assertFalse(untrusted.dropSavedToken);
        assertEquals("Can't reach Server", SavedSignIn.title("Server", untrusted));
        assertTrue(untrusted.message.contains("certificate"));
    }

    @Test
    public void rejectedTokenShowsPairing() {
        for (int status : new int[] {401, 403}) {
            PairingResult rejected = PairingResult.parseLogin(status, "{\"error\":\"invalid token\"}", "");
            assertEquals(PairingResult.Kind.REJECTED_CREDENTIAL, rejected.kind);
            SavedSignIn decision = SavedSignIn.afterLogin("Server", rejected);
            assertFalse(decision.connect);
            assertTrue(decision.showPairing);
            assertTrue(decision.dropSavedToken);
            assertEquals("Pair with Server", SavedSignIn.title("Server", decision));
        }

        PairingResult htmlForbidden = PairingResult.parseLogin(
                403, "<html><body>forbidden</body></html>", "");
        assertEquals(PairingResult.Kind.REJECTED_CREDENTIAL, htmlForbidden.kind);
        assertTrue(SavedSignIn.afterLogin("Server", htmlForbidden).showPairing);

        PairingResult pin = PairingResult.parse(403, "{\"error\":\"no\"}", "");
        assertFalse(pin.kind == PairingResult.Kind.REJECTED_CREDENTIAL);
    }

    @Test
    public void validSavedTokenConnectsWithoutCleartextExceptions() throws Exception {
        Set<String> permitted = cleartextHosts(releaseNetworkConfig());
        assertEquals(CLEARTEXT_HOSTS, permitted);

        PairingResult ok = PairingResult.parseLogin(
                200,
                "{\"ok\":true,\"token\":\"saved-token\"}",
                "ab_session=cookie-value; HttpOnly; Path=/");
        SavedSignIn decision = SavedSignIn.afterLogin("Server", ok);
        assertTrue(ok.ok);
        assertTrue(decision.connect);
        assertFalse(decision.showPairing);
        assertFalse(decision.dropSavedToken);
    }

    @Test
    public void cleartextStaysBlockedForAnyOtherHost() throws Exception {
        Path config = releaseNetworkConfig();
        Element root = xml(config).getDocumentElement();
        NodeList bases = root.getElementsByTagName("base-config");
        assertEquals(1, bases.getLength());
        assertEquals("false", ((Element) bases.item(0)).getAttribute("cleartextTrafficPermitted"));

        Set<String> permitted = cleartextHosts(config);
        assertEquals(CLEARTEXT_HOSTS, permitted);
        assertFalse(permitted.contains("127.0.1.50"));
        assertFalse(permitted.contains("127.0.1.165"));
        assertFalse(permitted.contains("10.0.0.5"));
        assertFalse(permitted.contains("example.com"));
        assertFalse(permitted.contains("laptop.example.net"));

        String releaseManifest = readText(moduleFile("src/main/AndroidManifest.xml"));
        assertFalse(releaseManifest.contains("usesCleartextTraffic=\"true\""));

        String text = readText(config);
        assertEquals(0, countOf(text, "cleartextTrafficPermitted=\"true\""));
        assertTrue(text.contains("cleartextTrafficPermitted=\"false\""));
    }

    @Test
    public void releaseBuildDoesNotReadDevAuth() {
        assertFalse(DevAuth.seedsFromFile(false));
        assertTrue(DevAuth.seedsFromFile(true));
        assertFalse(Files.exists(moduleFile("src/main/assets/dev-auth.json")));
        assertFalse(Files.exists(moduleFile("src/release/assets/dev-auth.json")));
        assertFalse(Files.exists(moduleFile("src/release/res/xml/network_security_config.xml")));
    }

    private static Set<String> cleartextHosts(Path config) throws Exception {
        Element root = xml(config).getDocumentElement();
        Set<String> hosts = new LinkedHashSet<>();
        NodeList configs = root.getElementsByTagName("domain-config");
        for (int i = 0; i < configs.getLength(); i++) {
            Element domainConfig = (Element) configs.item(i);
            if (!"true".equals(domainConfig.getAttribute("cleartextTrafficPermitted"))) {
                continue;
            }
            NodeList domains = domainConfig.getElementsByTagName("domain");
            for (int d = 0; d < domains.getLength(); d++) {
                Element domain = (Element) domains.item(d);
                assertEquals("false", domain.getAttribute("includeSubdomains"));
                hosts.add(domain.getTextContent().trim());
            }
        }
        return hosts;
    }

    private static org.w3c.dom.Document xml(Path config) throws Exception {
        DocumentBuilderFactory factory = DocumentBuilderFactory.newInstance();
        factory.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
        return factory.newDocumentBuilder().parse(config.toFile());
    }

    private static Path releaseNetworkConfig() {
        return moduleFile("src/main/res/xml/network_security_config.xml");
    }

    private static String readText(Path path) throws Exception {
        return new String(Files.readAllBytes(path), java.nio.charset.StandardCharsets.UTF_8);
    }

    private static int countOf(String text, String needle) {
        int count = 0;
        int from = 0;
        while (true) {
            int found = text.indexOf(needle, from);
            if (found < 0) return count;
            count++;
            from = found + needle.length();
        }
    }

    private static Path moduleFile(String relative) {
        Path dir = Path.of(System.getProperty("user.dir")).toAbsolutePath();
        for (int i = 0; i < 6 && dir != null; i++) {
            Path direct = dir.resolve(relative);
            if (Files.exists(direct)) return direct;
            Path nested = dir.resolve("android/app").resolve(relative);
            if (Files.exists(nested)) return nested;
            dir = dir.getParent();
        }
        return Path.of(relative);
    }
}
