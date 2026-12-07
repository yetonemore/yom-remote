package com.reducednonsense.yomremote;

import java.io.UnsupportedEncodingException;
import java.net.URI;
import java.net.URISyntaxException;
import java.net.URLDecoder;
import java.util.List;
import java.util.Locale;

/**
 * Decides whether a WebView navigation stays on the current YOMR machine,
 * switches to another already-enrolled machine, enrolls a new YOMR host, or
 * leaves the app for a normal external link.
 */
final class NavigationPolicy {
    enum Kind {
        STAY,
        SWITCH,
        ENROLL,
        EXTERNAL,
        IGNORE
    }

    static final class Decision {
        final Kind kind;
        final String endpointId;
        final String url;
        final String baseUrl;
        final String suggestedName;
        final boolean consumeInApp;

        private Decision(
                Kind kind,
                String endpointId,
                String url,
                String baseUrl,
                String suggestedName,
                boolean consumeInApp) {
            this.kind = kind;
            this.endpointId = endpointId;
            this.url = url;
            this.baseUrl = baseUrl;
            this.suggestedName = suggestedName;
            this.consumeInApp = consumeInApp;
        }
    }

    private NavigationPolicy() {}

    /** A new window (target=_blank or window.open) loads STAY in the current WebView. */
    static boolean loadsInCurrentWebView(Decision decision) {
        return decision != null && decision.kind == Kind.STAY;
    }

    static Decision decide(String url, String currentEndpointId, List<Endpoint> endpoints) {
        return decide(url, currentEndpointId, endpoints, false);
    }

    /**
     * {@code yomgSigningIn} is true only after the YOMG profile has entered
     * Cloudflare Access and has not yet landed back on a YOMG app page.
     * Inside that profile this method never returns ENROLL.
     */
    static Decision decide(
            String url,
            String currentEndpointId,
            List<Endpoint> endpoints,
            boolean yomgSigningIn) {
        if (url == null || url.isEmpty()) {
            return external(url);
        }
        String trimmed = url.trim();
        if (trimmed.startsWith("about:") || trimmed.startsWith("javascript:")) {
            return new Decision(Kind.IGNORE, null, trimmed, null, null, false);
        }

        Endpoint current = findById(currentEndpointId, endpoints);
        boolean yomgProfile = current != null && EndpointStore.isYomg(current);
        String fallback = browserFallback(trimmed);
        if (fallback != null) {
            Decision inner = decide(fallback, currentEndpointId, endpoints, yomgSigningIn);
            if (yomgProfile && inner.kind == Kind.ENROLL) {
                return yomgUnknown(current, trimmed, yomgSigningIn);
            }
            if (yomgProfile && inner.kind == Kind.EXTERNAL && isCloudflareHandoff(trimmed)) {
                return new Decision(Kind.IGNORE, current.id, trimmed, current.baseUrl, current.name, false);
            }
            return inner;
        }
        // The Cloudflare One app registers these schemes. Opening them is the
        // handoff that left the APK. Inside YOMG they are dropped.
        if (yomgProfile && isCloudflareHandoff(trimmed)) {
            return new Decision(Kind.IGNORE, current.id, trimmed, current.baseUrl, current.name, false);
        }

        URI uri;
        try {
            uri = new URI(trimmed);
        } catch (URISyntaxException error) {
            // A broken query must not become an Intent for Access or YOMG.
            if (forbidsIntent(trimmed)) {
                if (yomgProfile) {
                    return new Decision(Kind.STAY, current.id, trimmed, current.baseUrl, current.name, false);
                }
                return new Decision(
                        Kind.SWITCH, EndpointStore.YOMG_ID, trimmed, EndpointStore.YOMG_URL, "YOMG", true);
            }
            return external(trimmed);
        }

        String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
        if (!scheme.equals("http") && !scheme.equals("https")) {
            return external(trimmed);
        }
        if (isBrowserDownload(uri)) {
            return external(trimmed);
        }

        if (current != null && EndpointUrls.sameOrigin(trimmed, current.baseUrl)) {
            return new Decision(Kind.STAY, current.id, trimmed, current.baseUrl, current.name, false);
        }
        // Team domain, Access callbacks, the email code pages, and the
        // Cloudflare identity host all stay in the YOMG profile. They must
        // never leave through an Intent. The Cloudflare app owns some of
        // these hosts as verified App Links and would take an ACTION_VIEW.
        if (yomgProfile && isAccessFlow(uri)) {
            return new Decision(Kind.STAY, current.id, trimmed, current.baseUrl, current.name, false);
        }
        if (isAccessFlow(uri)) {
            return new Decision(
                    Kind.SWITCH, EndpointStore.YOMG_ID, trimmed, EndpointStore.YOMG_URL, "YOMG", true);
        }

        Endpoint known = findByOrigin(trimmed, endpoints);
        if (known != null) {
            return new Decision(Kind.SWITCH, known.id, trimmed, known.baseUrl, known.name, true);
        }

        if (EndpointStore.isYomgOrigin(trimmed)) {
            return new Decision(
                    Kind.SWITCH, EndpointStore.YOMG_ID, trimmed, EndpointStore.YOMG_URL, "YOMG", true);
        }

        // Inside YOMG, pairing is unreachable. Unknown hosts stay only while
        // sign-in is in progress. After that they leave the app.
        if (yomgProfile) {
            return yomgUnknown(current, trimmed, yomgSigningIn);
        }

        if (!looksLikeYomRemote(uri)) {
            return external(trimmed);
        }

        String baseUrl;
        try {
            baseUrl = EndpointUrls.origin(trimmed);
        } catch (IllegalArgumentException error) {
            return external(trimmed);
        }
        return new Decision(Kind.ENROLL, null, trimmed, baseUrl, suggestedName(uri), true);
    }

    static boolean looksLikeYomRemote(URI uri) {
        if (uri == null) return false;
        String host = uri.getHost();
        if (host == null || host.isBlank()) return false;
        // A private LAN IP is not enough — Server's APK server is :8888 on the
        // same address as Yom Remote, and those taps must open the browser.
        if (uri.getPort() == 8765) return true;
        if (isYomrAppPath(uri.getPath())) return true;
        String lowered = host.toLowerCase(Locale.ROOT);
        String path = uri.getPath();
        boolean home = path == null || path.isEmpty() || path.equals("/");
        return lowered.matches(".*[.]ts[.]net$") && home;
    }

    static boolean isCloudflareAccess(URI uri) {
        String lowered = hostOf(uri);
        if (lowered == null) return false;
        return lowered.equals("cloudflareaccess.com")
                || lowered.endsWith(".cloudflareaccess.com")
                || lowered.equals("cloudflareaccess.org")
                || lowered.endsWith(".cloudflareaccess.org");
    }

    /**
     * Hosts that always stay in the YOMG profile: the team domain (login page
     * and an email code, when Cloudflare offers one), Access callbacks,
     * dash.cloudflare.com, and id.cloudflare.com. A host that is not in this
     * list, including oidc.iam.cfapi.net, is not given its own exception.
     * Inside YOMG it stays only during sign-in, then leaves the app.
     */
    static boolean isAccessFlow(URI uri) {
        if (isCloudflareAccess(uri)) return true;
        String host = hostOf(uri);
        if (host == null) return false;
        // A lookalike such as cloudflareaccess.com.evil.test is not Access,
        // even when its path is /cdn-cgi/access. Real callbacks on
        // gateway.example.com are already the current origin.
        return host.equals("dash.cloudflare.com") || host.equals("id.cloudflare.com");
    }

    private static String hostOf(URI uri) {
        if (uri == null) return null;
        String host = uri.getHost();
        if (host == null || host.isBlank()) return null;
        return host.toLowerCase(Locale.ROOT);
    }

    /** Access and YOMG URLs must never be handed to ACTION_VIEW. */
    static boolean forbidsIntent(String url) {
        if (url == null || url.isBlank()) return false;
        String trimmed = url.trim();
        String fallback = browserFallback(trimmed);
        String candidate = fallback != null ? fallback : trimmed;
        try {
            URI uri = new URI(candidate);
            if (isAccessFlow(uri)) return true;
            String host = uri.getHost();
            return host != null && host.equalsIgnoreCase("gateway.example.com");
        } catch (URISyntaxException error) {
            return rawHostForbidsIntent(candidate);
        }
    }

    static boolean rawHostForbidsIntent(String url) {
        if (url == null) return false;
        String lower = url.trim().toLowerCase(Locale.ROOT);
        int scheme = lower.indexOf("://");
        if (scheme < 0) return false;
        int start = scheme + 3;
        int end = start;
        while (end < lower.length()) {
            char c = lower.charAt(end);
            if (c == '/' || c == '?' || c == '#' || c == ':') break;
            end++;
        }
        if (end == start) return false;
        String host = lower.substring(start, end);
        if (host.equals("gateway.example.com")
                || host.equals("dash.cloudflare.com")
                || host.equals("id.cloudflare.com")) {
            return true;
        }
        if (host.equals("cloudflareaccess.com") || host.endsWith(".cloudflareaccess.com")) return true;
        return host.equals("cloudflareaccess.org") || host.endsWith(".cloudflareaccess.org");
    }

    /** Callback and authorized pages on the YOMG host are still part of sign-in. */
    static boolean isYomgAccessPath(String url) {
        URI uri = yomgHttps(url);
        if (uri == null) return false;
        String path = uri.getPath() == null ? "" : uri.getPath();
        return path.startsWith("/cdn-cgi/access");
    }

    /** A YOMG page that is not an Access callback. Landing here ends sign-in. */
    static boolean isYomgAppPage(String url) {
        URI uri = yomgHttps(url);
        if (uri == null) return false;
        String path = uri.getPath() == null ? "" : uri.getPath();
        return !path.startsWith("/cdn-cgi/access");
    }

    private static URI yomgHttps(String url) {
        if (url == null || url.isBlank()) return null;
        try {
            URI uri = new URI(url.trim());
            String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
            if (!scheme.equals("https")) return null;
            String host = hostOf(uri);
            if (host == null || !host.equals("gateway.example.com")) return null;
            return uri;
        } catch (URISyntaxException error) {
            return null;
        }
    }

    private static Decision yomgUnknown(Endpoint current, String url, boolean signingIn) {
        if (signingIn) {
            return new Decision(Kind.STAY, current.id, url, current.baseUrl, current.name, false);
        }
        return external(url);
    }

    static boolean isAccessUrl(String url) {
        if (url == null || url.isBlank()) return false;
        String fallback = browserFallback(url.trim());
        String candidate = fallback != null ? fallback : url.trim();
        try {
            URI uri = new URI(candidate);
            return isAccessFlow(uri);
        } catch (URISyntaxException error) {
            return false;
        }
    }

    /** https fallback embedded in an intent:// URL, or null. */
    static String browserFallback(String url) {
        if (url == null) return null;
        String lower = url.toLowerCase(Locale.ROOT);
        String key = "s.browser_fallback_url=";
        int marker = lower.indexOf(key);
        if (marker < 0) return null;
        String rest = url.substring(marker + key.length());
        int end = rest.indexOf(';');
        if (end >= 0) rest = rest.substring(0, end);
        try {
            String decoded = URLDecoder.decode(rest, "UTF-8");
            if (decoded.startsWith("http://") || decoded.startsWith("https://")) return decoded;
        } catch (IllegalArgumentException | UnsupportedEncodingException error) {
            return null;
        }
        return null;
    }

    static boolean isCloudflareHandoff(String url) {
        if (url == null) return false;
        String lower = url.trim().toLowerCase(Locale.ROOT);
        if (lower.startsWith("com.cloudflare.warp:")
                || lower.startsWith("cloudflareone:")
                || lower.startsWith("cloudflare-one:")) {
            return true;
        }
        if (!lower.startsWith("intent:")) return false;
        return lower.contains("cloudflare");
    }

    static boolean isBrowserDownload(URI uri) {
        if (uri == null) return false;
        int port = uri.getPort();
        if (port == 8888 || port == 8443) return true;
        String path = uri.getPath() == null ? "" : uri.getPath().toLowerCase(Locale.ROOT);
        return path.endsWith(".apk") || path.startsWith("/downloads");
    }

    static String suggestedName(URI uri) {
        String host = uri.getHost();
        if (host == null || host.isBlank()) return "Yom Remote";
        if (isIpv4(host) || host.contains(":")) return host;
        int dot = host.indexOf('.');
        if (dot > 0) return host.substring(0, dot);
        return host;
    }

    private static Decision external(String url) {
        return new Decision(Kind.EXTERNAL, null, url, null, null, true);
    }

    private static Endpoint findById(String endpointId, List<Endpoint> endpoints) {
        if (endpointId == null || endpoints == null) return null;
        for (Endpoint endpoint : endpoints) {
            if (endpointId.equals(endpoint.id)) return endpoint;
        }
        return null;
    }

    private static Endpoint findByOrigin(String url, List<Endpoint> endpoints) {
        if (endpoints == null) return null;
        for (Endpoint endpoint : endpoints) {
            if (EndpointUrls.sameOrigin(url, endpoint.baseUrl)) return endpoint;
        }
        return null;
    }

    private static boolean isYomrAppPath(String path) {
        if (path == null || path.isEmpty()) return false;
        String normalized = path.toLowerCase(Locale.ROOT);
        if (normalized.length() > 1 && normalized.endsWith("/")) {
            normalized = normalized.substring(0, normalized.length() - 1);
        }
        return normalized.equals("/fleet")
                || normalized.equals("/static/fleet.html")
                || normalized.equals("/pair")
                || normalized.equals("/auth")
                || normalized.equals("/health")
                || normalized.equals("/files")
                || normalized.equals("/sw.js")
                || normalized.startsWith("/c/")
                || normalized.startsWith("/api/v1")
                || normalized.startsWith("/search");
    }

    private static boolean isPrivateOrTailnetHost(String host) {
        String lowered = host.toLowerCase(Locale.ROOT);
        if (lowered.matches(".*[.]ts[.]net$")) return true;
        if (isIpv4(lowered)) return isPrivateIpv4(lowered);
        if (lowered.equals("::1") || lowered.equals("[::1]")) return true;
        if (lowered.startsWith("fc") || lowered.startsWith("fd") || lowered.startsWith("fe80")) {
            return lowered.contains(":");
        }
        return false;
    }

    private static boolean isIpv4(String host) {
        String[] parts = host.split("\\.");
        if (parts.length != 4) return false;
        for (String part : parts) {
            try {
                int value = Integer.parseInt(part);
                if (value < 0 || value > 255) return false;
            } catch (NumberFormatException error) {
                return false;
            }
        }
        return true;
    }

    private static boolean isPrivateIpv4(String host) {
        String[] parts = host.split("\\.");
        int a = Integer.parseInt(parts[0]);
        int b = Integer.parseInt(parts[1]);
        if (a == 10 || a == 127) return true;
        if (a == 192 && b == 168) return true;
        if (a == 172 && b >= 16 && b <= 31) return true;
        if (a == 100 && b >= 64 && b <= 127) return true;
        return false;
    }
}
