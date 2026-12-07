package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotEquals;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.util.Arrays;
import java.util.List;
import org.junit.Test;

public final class NavigationPolicyTest {
    private static final Endpoint WORKSTATION = new Endpoint(
            "workstation-id", "Workstation", "http://127.0.0.2:8765");
    private static final Endpoint SERVER = new Endpoint(
            "server-id", "Server", "https://127.0.0.3");
    private static final Endpoint Laptop = new Endpoint(
            "laptop-id", "Laptop", "https://laptop.example.net");
    private static final Endpoint YOMG = new Endpoint(
            EndpointStore.YOMG_ID, "YOMG", EndpointStore.YOMG_URL);
    private static final List<Endpoint> MACHINES = Arrays.asList(WORKSTATION, SERVER);
    private static final List<Endpoint> MACHINES_WITH_LAPTOP = Arrays.asList(WORKSTATION, SERVER, Laptop);
    private static final List<Endpoint> MACHINES_WITH_YOMG = Arrays.asList(WORKSTATION, SERVER, Laptop, YOMG);

    @Test
    public void staysInsideCurrentMachineOrigin() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "http://127.0.0.2:8765/c/abc", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
    }

    @Test
    public void switchesKnownServerInsteadOfOpeningTheBrowser() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://127.0.0.3/", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals("server-id", decision.endpointId);
        assertEquals("https://127.0.0.3/", decision.url);
        assertTrue(decision.consumeInApp);
    }

    @Test
    public void switchesKnownServerChatDeepLink() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://127.0.0.3/c/chat-1", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals("server-id", decision.endpointId);
        assertEquals("https://127.0.0.3/c/chat-1", decision.url);
    }

    @Test
    public void switchesKnownLaptopInsteadOfOpeningTheBrowser() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://laptop.example.net/", "workstation-id", MACHINES_WITH_LAPTOP);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals("laptop-id", decision.endpointId);
        assertTrue(decision.consumeInApp);
    }

    @Test
    public void enrollsUnknownLanYomrInsteadOfOpeningTheBrowser() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "http://127.0.1.50:8765/", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.ENROLL, decision.kind);
        assertEquals("http://127.0.1.50:8765", decision.baseUrl);
        assertEquals("127.0.1.50", decision.suggestedName);
        assertNull(decision.endpointId);
    }

    @Test
    public void enrollsUnknownTailscaleYomr() {
        String baseUrl = "https://" + String.join(".", "host", "example", "ts", "net");
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                baseUrl + "/", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.ENROLL, decision.kind);
        assertEquals(baseUrl, decision.baseUrl);
        assertEquals("host", decision.suggestedName);
    }

    @Test
    public void enrollsUnknownHostWhenPathIsAYomrAppPath() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://yomr.example.test/pair", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.ENROLL, decision.kind);
        assertEquals("https://yomr.example.test", decision.baseUrl);
    }

    @Test
    public void leavesLanApkDownloadsInTheBrowser() {
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "http://127.0.0.3:8888/yom-remote-0.3.14-dev.apk",
                        "workstation-id",
                        MACHINES).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "http://127.0.0.3:8888/yom-remote.apk",
                        "workstation-id",
                        MACHINES).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://127.0.0.3/downloads/yom-remote.apk",
                        "workstation-id",
                        MACHINES).kind);
    }

    @Test
    public void switchesYomgInsteadOfOpeningTheBrowser() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://gateway.example.com/", "workstation-id", MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
        assertEquals("YOMG", decision.suggestedName);
        assertTrue(decision.consumeInApp);
    }

    @Test
    public void switchesYomgDeepLink() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://gateway.example.com/m/server/", "workstation-id", MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
    }

    @Test
    public void staysInsideYomgOrigin() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://gateway.example.com/m/server/?x=1", EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertEquals(false, decision.consumeInApp);
    }

    @Test
    public void keepsCloudflareAccessInsideTheYomgProfile() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?redirect_url=%2F",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
        assertEquals(false, decision.consumeInApp);
    }

    @Test
    public void sendsCloudflareAccessFromAMachineIntoTheYomgProfile() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com",
                "workstation-id",
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
        assertTrue(decision.consumeInApp);
    }

    @Test
    public void keepsTheTeamDomainInsideYomgWhateverThePath() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://example-team.cloudflareaccess.com/any/path?kid=SECRET",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertEquals(false, decision.consumeInApp);
        assertTrue(decision.url.contains("kid=SECRET"));
        assertTrue(NavigationPolicy.forbidsIntent(decision.url));
    }

    @Test
    public void keepsEmailOneTimeCodePageInsideYomg() {
        String url = "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/"
                + "gateway.example.com?email=owner@example.test&otp=123456";
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertTrue(NavigationPolicy.loadsInCurrentWebView(decision));
    }

    @Test
    public void keepsAccessCallbackAndAuthorizedInsideYomg() {
        assertEquals(
                NavigationPolicy.Kind.STAY,
                NavigationPolicy.decide(
                        "https://gateway.example.com/cdn-cgi/access/callback?token=SECRET",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.STAY,
                NavigationPolicy.decide(
                        "https://gateway.example.com/cdn-cgi/access/authorized?token=SECRET",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.STAY,
                NavigationPolicy.decide(
                        "https://oauth-callbacks.cloudflareaccess.com/cdn-cgi/access/outbound-oauth-callback?code=SECRET",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
    }

    @Test
    public void keepsTheCloudflareIdentityHostInsideYomg() {
        NavigationPolicy.Decision auth = NavigationPolicy.decide(
                "https://dash.cloudflare.com/oauth2/auth?code_challenge=SECRET&redirect_uri=https%3A%2F%2Foauth-callbacks.cloudflareaccess.com%2Fcdn-cgi%2Faccess%2Foutbound-oauth-callback",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, auth.kind);
        assertTrue(NavigationPolicy.loadsInCurrentWebView(auth));
        NavigationPolicy.Decision login = NavigationPolicy.decide(
                "https://dash.cloudflare.com/login?login_challenge=SECRET",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, login.kind);
        assertTrue(NavigationPolicy.forbidsIntent(login.url));
    }

    @Test
    public void keepsTheYomAppLinkInsideYomg() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://gateway.example.com/app/",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertTrue(NavigationPolicy.loadsInCurrentWebView(decision));
        assertTrue(NavigationPolicy.forbidsIntent(decision.url));
    }

    @Test
    public void blankIdentityLinkLoadsInTheSameWebView() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://dash.cloudflare.com/oauth2/auth?code_challenge=SECRET",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertTrue(NavigationPolicy.loadsInCurrentWebView(decision));
    }

    @Test
    public void cloudflareAppIntentStaysOnItsHttpsFallback() {
        String intent = "intent://open#Intent;scheme=com.cloudflare.warp;package=com.cloudflare.cloudflareone;"
                + "S.browser_fallback_url=https%3A%2F%2Fdash.cloudflare.com%2Flogin%3Flogin_challenge%3DSECRET;end";
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                intent, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertTrue(decision.url.startsWith("https://dash.cloudflare.com/login"));
        assertEquals(
                NavigationPolicy.Kind.IGNORE,
                NavigationPolicy.decide(
                        "com.cloudflare.warp://connect",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
    }

    @Test
    public void accessSignInChainStaysInsideYomg() {
        String[] chain = new String[] {
            "https://gateway.example.com/",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET&meta=SECRET",
            "https://dash.cloudflare.com/oauth2/auth?code_challenge=SECRET",
            "https://dash.cloudflare.com/login?login_challenge=SECRET",
            "https://oauth-callbacks.cloudflareaccess.com/cdn-cgi/access/outbound-oauth-callback?code=SECRET",
            "https://gateway.example.com/cdn-cgi/access/callback?token=SECRET",
            "https://gateway.example.com/cdn-cgi/access/authorized?token=SECRET",
            "https://gateway.example.com/app/"
        };
        for (String url : chain) {
            NavigationPolicy.Decision decision = NavigationPolicy.decide(
                    url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
            assertEquals(url, NavigationPolicy.Kind.STAY, decision.kind);
            assertTrue(NavigationPolicy.forbidsIntent(url));
        }
    }

    /**
     * Live login page on 2026-10-14 has no email form. Cloudflare's one-time
     * PIN, when offered, stays on the team host and then returns to YOMG.
     */
    @Test
    public void emailOneTimeCodeChainStaysInsideYomg() {
        String[] chain = new String[] {
            "https://gateway.example.com/",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET&meta=SECRET&redirect_url=%2F",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?email=owner@example.test",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?email=owner@example.test&otp=123456",
            "https://gateway.example.com/cdn-cgi/access/callback?token=SECRET",
            "https://gateway.example.com/cdn-cgi/access/authorized?token=SECRET",
            "https://gateway.example.com/",
            "https://gateway.example.com/app/"
        };
        assertChainStays(chain);
    }

    /**
     * Measured chain. The only identity provider on the login page is
     * Cloudflare. Its button is dash.cloudflare.com/oauth2/auth, returning
     * through oauth-callbacks.cloudflareaccess.com. The Access OIDC issuer is
     * oidc.cloudflareaccess.com. oidc.cloudflareaccess.org/auth is the hop
     * 0.3.18 named "oidc" and sent to pairing.
     */
    @Test
    public void cloudflareOidcSignInChainStaysInsideYomg() {
        String[] chain = new String[] {
            "https://gateway.example.com/",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET&meta=SECRET&redirect_url=%2F",
            "https://dash.cloudflare.com/oauth2/auth?client_id=00000000-0000-4000-8000-000000000001&code_challenge=SECRET&redirect_uri=https%3A%2F%2Foauth-callbacks.cloudflareaccess.com%2Fcdn-cgi%2Faccess%2Foutbound-oauth-callback&response_type=code&scope=user%3Aread&state=SECRET",
            "https://dash.cloudflare.com/login?login_challenge=SECRET",
            "https://id.cloudflare.com/login?login_challenge=SECRET",
            "https://oauth-callbacks.cloudflareaccess.com/cdn-cgi/access/outbound-oauth-callback?code=SECRET&state=SECRET",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/callback",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/client/authorization",
            "https://oidc.cloudflareaccess.com/",
            "https://oidc.cloudflareaccess.com/.well-known/openid-configuration",
            "https://oidc.cloudflareaccess.org/auth",
            "https://oidc.cloudflareaccess.org/cdn-cgi/access/callback?token=SECRET",
            "https://gateway.example.com/cdn-cgi/access/callback?token=SECRET",
            "https://gateway.example.com/cdn-cgi/access/authorized?token=SECRET",
            "https://gateway.example.com/",
            "https://gateway.example.com/app/"
        };
        assertChainStays(chain);
        NavigationPolicy.Decision named = NavigationPolicy.decide(
                "https://oidc.cloudflareaccess.org/auth",
                EndpointStore.YOMG_ID,
                MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, named.kind);
        assertEquals("YOMG", named.suggestedName);
        assertNotEquals("oidc", named.suggestedName);
    }

    @Test
    public void oidcAccessHostFromAMachineOpensYomgInsteadOfPairing() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://oidc.cloudflareaccess.org/auth", "workstation-id", MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
        assertNotEquals(NavigationPolicy.Kind.ENROLL, decision.kind);
    }

    @Test
    public void yomgProfileNeverEnrollsAutomatically() {
        String[] urls = new String[] {
            "https://gateway.example.com/",
            "https://gateway.example.com/app/",
            "https://gateway.example.com/cdn-cgi/access/callback?token=SECRET",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com",
            "https://dash.cloudflare.com/oauth2/auth",
            "https://oidc.cloudflareaccess.com/",
            "https://oidc.cloudflareaccess.org/auth",
            "https://oidc.example.test/auth",
            "https://oidc.example.test/pair",
            "http://127.0.1.50:8765/",
            "https://server.example.net/",
            "https://yomr.example.test/c/chat-1",
            "https://github.com/yetonemore/yom-remote"
        };
        for (String url : urls) {
            NavigationPolicy.Decision decision = NavigationPolicy.decide(
                    url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
            assertNotEquals(url, NavigationPolicy.Kind.ENROLL, decision.kind);
        }
        assertEquals(
                NavigationPolicy.Kind.ENROLL,
                NavigationPolicy.decide(
                        "http://127.0.1.50:8765/", "workstation-id", MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.ENROLL,
                NavigationPolicy.decide(
                        "https://oidc.example.test/auth", "workstation-id", MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://github.com/yetonemore/yom-remote",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
    }

    private static void assertChainStays(String[] chain) {
        for (String url : chain) {
            NavigationPolicy.Decision decision = NavigationPolicy.decide(
                    url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
            assertEquals(url, NavigationPolicy.Kind.STAY, decision.kind);
            assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
            assertTrue(NavigationPolicy.forbidsIntent(url));
            assertTrue(NavigationPolicy.loadsInCurrentWebView(decision));
        }
    }

    @Test
    public void ordinaryLinksFromYomgStillLeave() {
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://github.com/yetonemore/yom-remote",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://www.cloudflare.com/products/zero-trust/",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://dash.cloudflare.com.evil.test/oauth2/auth",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://example-team.cloudflareaccess.com.evil.test/cdn-cgi/access/login",
                        EndpointStore.YOMG_ID,
                        MACHINES_WITH_YOMG).kind);
    }

    @Test
    public void illegalAccessQueryStillDoesNotBecomeAnIntent() {
        String url = "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET|broken";
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
        assertTrue(NavigationPolicy.forbidsIntent(url));
        assertEquals(false, NavigationPolicy.forbidsIntent("https://gateway.example.com.evil.test/app/"));
    }

    @Test
    public void opensYomgInAppEvenWhenTheRowIsMissing() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://gateway.example.com/status", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.SWITCH, decision.kind);
        assertEquals(EndpointStore.YOMG_ID, decision.endpointId);
        assertEquals(EndpointStore.YOMG_URL, decision.baseUrl);
        assertEquals("YOMG", decision.suggestedName);
    }

    @Test
    public void leavesLookalikeYomgHostsInTheBrowser() {
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://gateway.example.com.evil.test/", "workstation-id", MACHINES).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "http://gateway.example.com/", "workstation-id", MACHINES).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://not-gateway.example.com/", "workstation-id", MACHINES).kind);
    }

    @Test
    public void yomgRowDoesNotChangeMachineSwitching() {
        NavigationPolicy.Decision server = NavigationPolicy.decide(
                "https://127.0.0.3/c/chat-1", "workstation-id", MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, server.kind);
        assertEquals("server-id", server.endpointId);
        NavigationPolicy.Decision laptop = NavigationPolicy.decide(
                "https://laptop.example.net/", "workstation-id", MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, laptop.kind);
        assertEquals("laptop-id", laptop.endpointId);
        NavigationPolicy.Decision workstation = NavigationPolicy.decide(
                "http://127.0.0.2:8765/c/abc", "server-id", MACHINES_WITH_YOMG);
        assertEquals(NavigationPolicy.Kind.SWITCH, workstation.kind);
        assertEquals("workstation-id", workstation.endpointId);
    }

    @Test
    public void leavesOrdinaryExternalSitesInTheBrowser() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://github.com/yetonemore/yom-remote", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.EXTERNAL, decision.kind);
    }

    @Test
    public void leavesPublicWebsiteHomepagesInTheBrowser() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "https://example.com/", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.EXTERNAL, decision.kind);
    }

    @Test
    public void leavesMailtoAndNonWebSchemesExternal() {
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide("mailto:operator@example.test", "workstation-id", MACHINES).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide("intent://scan/#Intent;end", "workstation-id", MACHINES).kind);
    }

    @Test
    public void treatsBlankPopupPlaceholdersAsIgnored() {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                "about:blank", "workstation-id", MACHINES);
        assertEquals(NavigationPolicy.Kind.IGNORE, decision.kind);
    }

    @Test
    public void consumeInAppMeansTheWebViewMustNotLoadOrLeaveTheApp() {
        assertTrue(NavigationPolicy.decide(
                "https://127.0.0.3/", "workstation-id", MACHINES).consumeInApp);
        assertTrue(NavigationPolicy.decide(
                "http://127.0.1.50:8765/", "workstation-id", MACHINES).consumeInApp);
        assertTrue(NavigationPolicy.decide(
                "https://github.com/yetonemore/yom-remote", "workstation-id", MACHINES).consumeInApp);
        assertEquals(
                false,
                NavigationPolicy.decide("http://127.0.0.2:8765/", "workstation-id", MACHINES).consumeInApp);
    }

    @Test
    public void signInTraceStaysAndNeverEnrolls() {
        String login = "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET";
        String oauth = "https://dash.cloudflare.com/oauth2/auth?code_challenge=SECRET";
        String dashLogin = "https://dash.cloudflare.com/login?login_challenge=SECRET";
        String oidc = "https://oidc.iam.cfapi.net/api/v1/sso/init?state=SECRET";
        String[] oldestFirst = new String[] {login, oauth, dashLogin, oidc};

        YomgSignIn signIn = new YomgSignIn();
        NavigationTrace trace = new NavigationTrace();
        for (String url : oldestFirst) {
            NavigationPolicy.Decision decision = NavigationPolicy.decide(
                    url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, signIn.isActive());
            assertEquals(url, NavigationPolicy.Kind.STAY, decision.kind);
            assertNotEquals(url, NavigationPolicy.Kind.ENROLL, decision.kind);
            signIn.observe(EndpointStore.YOMG_ID, url, MACHINES_WITH_YOMG);
            trace.record(url, decision.kind);
        }
        assertTrue(signIn.isActive());
        List<String> lines = trace.snapshot();
        assertEquals("oidc.iam.cfapi.net/api/v1/sso/init STAY", lines.get(0));
        assertEquals("dash.cloudflare.com/login STAY", lines.get(1));
        assertEquals("dash.cloudflare.com/oauth2/auth STAY", lines.get(2));
        assertEquals(
                "example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com STAY",
                lines.get(3));
        assertFalse(trace.render().contains("SECRET"));

        assertEquals(
                NavigationPolicy.Kind.STAY,
                NavigationPolicy.decide(
                        "https://accounts.google.com/o/oauth2/v2/auth?client_id=SECRET",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, true).kind);
        assertEquals(
                NavigationPolicy.Kind.STAY,
                NavigationPolicy.decide(
                        "https://github.com/yetonemore/yom-remote",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, true).kind);
        assertEquals(
                NavigationPolicy.Kind.STAY,
                NavigationPolicy.decide(
                        "http://127.0.1.50:8765/",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, true).kind);
        assertEquals(
                NavigationPolicy.Kind.SWITCH,
                NavigationPolicy.decide(
                        "http://127.0.0.2:8765/",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, true).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "http://127.0.0.3:8888/test/yom-remote-0.3.20-dev-test.apk",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, true).kind);

        signIn.observe(EndpointStore.YOMG_ID, "https://gateway.example.com/app/", MACHINES_WITH_YOMG);
        assertFalse(signIn.isActive());
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(oidc, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, signIn.isActive()).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://accounts.google.com/o/oauth2/v2/auth",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, false).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://github.com/yetonemore/yom-remote",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, false).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "http://127.0.1.50:8765/",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, false).kind);
        assertEquals(
                NavigationPolicy.Kind.EXTERNAL,
                NavigationPolicy.decide(
                        "https://oidc.iam.cfapi.net/api/v1/sso/init",
                        EndpointStore.YOMG_ID, MACHINES_WITH_YOMG).kind);

        String[] neverPair = new String[] {
            oidc,
            "https://oidc.iam.cfapi.net/api/v1/sso/init",
            "https://accounts.google.com/o/oauth2/v2/auth",
            "https://github.com/yetonemore/yom-remote",
            "http://127.0.1.50:8765/",
            "https://server.example.net/",
            "https://yomr.example.test/pair",
            "https://gateway.example.com/",
            "https://gateway.example.com/app/"
        };
        for (boolean signingIn : new boolean[] {false, true}) {
            for (String url : neverPair) {
                assertNotEquals(
                        url + " signingIn=" + signingIn,
                        NavigationPolicy.Kind.ENROLL,
                        NavigationPolicy.decide(url, EndpointStore.YOMG_ID, MACHINES_WITH_YOMG, signingIn).kind);
            }
        }
        assertEquals(
                NavigationPolicy.Kind.ENROLL,
                NavigationPolicy.decide(
                        "http://127.0.1.50:8765/", "workstation-id", MACHINES_WITH_YOMG, false).kind);
    }
}
