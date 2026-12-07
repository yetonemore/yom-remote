package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.util.Arrays;
import java.util.List;
import org.junit.Test;

public final class NavigationTraceTest {
    private static final List<Endpoint> MACHINES = Arrays.asList(
            new Endpoint("workstation-id", "Workstation", "http://127.0.0.2:8765"),
            new Endpoint(EndpointStore.YOMG_ID, "YOMG", EndpointStore.YOMG_URL));

    @Test
    public void recordsHostAndPathWithoutQuerySecrets() {
        NavigationTrace trace = new NavigationTrace();
        String[] chain = new String[] {
            "https://gateway.example.com/",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?kid=SECRET&meta=SECRET",
            "https://dash.cloudflare.com/oauth2/auth?code_challenge=SECRET",
            "https://dash.cloudflare.com/login?login_challenge=SECRET",
            "https://oauth-callbacks.cloudflareaccess.com/cdn-cgi/access/outbound-oauth-callback?code=SECRET",
            "https://oidc.cloudflareaccess.com/?token=SECRET",
            "https://oidc.cloudflareaccess.org/auth?token=SECRET",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/client/authorization?token=SECRET",
            "https://gateway.example.com/cdn-cgi/access/callback?token=SECRET",
            "https://gateway.example.com/cdn-cgi/access/authorized?token=SECRET",
            "https://example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com?email=owner@example.test&otp=123456",
            "https://gateway.example.com/app/"
        };
        for (String url : chain) {
            NavigationPolicy.Decision decision = NavigationPolicy.decide(
                    url, EndpointStore.YOMG_ID, MACHINES);
            assertEquals(NavigationPolicy.Kind.STAY, decision.kind);
            trace.record(url, decision.kind);
        }
        String rendered = trace.render();
        assertFalse(rendered.contains("SECRET"));
        assertFalse(rendered.contains("otp"));
        assertFalse(rendered.contains("owner@"));
        assertFalse(rendered.contains("?"));
        List<String> lines = trace.snapshot();
        assertEquals("gateway.example.com/app/ STAY", lines.get(0));
        assertEquals(
                "example-team.cloudflareaccess.com/cdn-cgi/access/login/gateway.example.com STAY",
                lines.get(1));
        assertEquals("gateway.example.com/ STAY", lines.get(lines.size() - 1));
    }

    @Test
    public void blankLinkIsAStayDecisionWithNoSecretInTheTrace() {
        String url = "https://dash.cloudflare.com/oauth2/auth?code_challenge=SECRET";
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                url, EndpointStore.YOMG_ID, MACHINES);
        assertTrue(NavigationPolicy.loadsInCurrentWebView(decision));
        NavigationTrace trace = new NavigationTrace();
        trace.record(url, decision.kind);
        assertEquals("dash.cloudflare.com/oauth2/auth STAY", trace.snapshot().get(0));
        assertFalse(trace.render().contains("SECRET"));
    }

    @Test
    public void keepsTheLastFiftyDecisions() {
        NavigationTrace trace = new NavigationTrace();
        for (int i = 0; i < 60; i++) {
            trace.record("https://gateway.example.com/m/" + i + "?token=SECRET", NavigationPolicy.Kind.STAY);
        }
        assertEquals(50, trace.snapshot().size());
        assertEquals("gateway.example.com/m/59 STAY", trace.snapshot().get(0));
        assertEquals("gateway.example.com/m/10 STAY", trace.snapshot().get(49));
        assertFalse(trace.render().contains("SECRET"));
        assertFalse(trace.render().contains("/m/9 "));
    }

    @Test
    public void intentFallbackDropsTheSecret() {
        String intent = "intent://open#Intent;scheme=com.cloudflare.warp;package=com.cloudflare.cloudflareone;"
                + "S.browser_fallback_url=https%3A%2F%2Fdash.cloudflare.com%2Flogin%3Flogin_challenge%3DSECRET;end";
        NavigationTrace trace = new NavigationTrace();
        trace.record(intent, NavigationPolicy.Kind.STAY);
        assertEquals("dash.cloudflare.com/login STAY", trace.snapshot().get(0));
        assertFalse(trace.render().contains("SECRET"));
        trace.record("com.cloudflare.warp://connect", NavigationPolicy.Kind.IGNORE);
        assertEquals("cloudflare-app IGNORE", trace.snapshot().get(0));
    }
}
