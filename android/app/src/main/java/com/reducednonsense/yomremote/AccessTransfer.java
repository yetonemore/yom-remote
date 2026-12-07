package com.reducednonsense.yomremote;

import java.io.UnsupportedEncodingException;
import java.net.URI;
import java.net.URISyntaxException;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;

/**
 * The browser handoff used by {@code cloudflared access login}.
 * Chrome loads {@code /cdn-cgi/access/cli}. After sign-in, the app token
 * is fetched from {@code https://login.cloudflareaccess.org/transfer/}.
 */
final class AccessTransfer {
    static final String TRANSFER_ORIGIN = "https://login.cloudflareaccess.org/";
    static final String METADATA_HEADER = "cf-access-metadata-request";
    static final String METADATA_HEADER_VALUE = "true";
    static final String METADATA_RESPONSE_HEADER = "cf-access-metadata";

    private AccessTransfer() {}

    static boolean isAccessLoginPage(String url) {
        URI uri = httpUri(url);
        if (uri == null) return false;
        String host = hostOf(uri);
        if (host == null) return false;
        if (!host.equals("cloudflareaccess.com") && !host.endsWith(".cloudflareaccess.com")) {
            return false;
        }
        String path = uri.getPath() == null ? "" : uri.getPath();
        return path.contains("/cdn-cgi/access/login/");
    }

    /** App audience from the edge metadata JWT. Null when the claims are unusable. */
    static String audienceFromMetadata(String jwt, String expectedHost) {
        String payload = jwtPayloadJson(jwt);
        if (payload == null || expectedHost == null) return null;
        String type = jsonStringField(payload, "type");
        String hostname = jsonStringField(payload, "hostname");
        String authDomain = jsonStringField(payload, "auth_domain");
        String aud = jsonStringField(payload, "aud");
        if (!"match".equals(type) || aud == null || aud.isBlank()) return null;
        if (!expectedHost.equalsIgnoreCase(hostname)) return null;
        if (authDomain == null) return null;
        String domainHost = authDomain.toLowerCase(Locale.ROOT);
        int slash = domainHost.indexOf("://");
        if (slash >= 0) domainHost = domainHost.substring(slash + 3);
        int cut = domainHost.indexOf('/');
        if (cut >= 0) domainHost = domainHost.substring(0, cut);
        if (!domainHost.equals("cloudflareaccess.com") && !domainHost.endsWith(".cloudflareaccess.com")) {
            return null;
        }
        return aud;
    }

    /**
     * CLI URL. {@code publicKeyToken} is the base64url capability, not a secret.
     * Query encoding matches Go's {@code url.Values.Encode}.
     */
    static String buildCliUrl(String appOrigin, String aud, String publicKeyToken, boolean autoClose) {
        if (appOrigin == null || aud == null || aud.isBlank() || publicKeyToken == null || publicKeyToken.isBlank()) {
            throw new IllegalArgumentException("missing access transfer fields");
        }
        String origin = appOrigin.endsWith("/") ? appOrigin.substring(0, appOrigin.length() - 1) : appOrigin;
        String inner = origin + "/?" + form(Arrays.asList(
                pair("aud", aud),
                pair("token", publicKeyToken)));
        List<String[]> outer = new ArrayList<>();
        outer.add(pair("aud", aud));
        if (autoClose) outer.add(pair("close_interstitial", "true"));
        outer.add(pair("edge_token_transfer", "true"));
        outer.add(pair("redirect_url", inner));
        outer.add(pair("send_org_token", "true"));
        outer.add(pair("token", publicKeyToken));
        outer.sort(Comparator.comparing(row -> row[0]));
        return origin + "/cdn-cgi/access/cli?" + form(outer);
    }

    static String pollUrl(String publicKeyToken) {
        return TRANSFER_ORIGIN + "transfer/" + publicKeyToken;
    }

    /** {@code app_token} from the decrypted transfer body, or null. */
    static String appTokenFromTransfer(String json) {
        if (json == null || json.isBlank()) return null;
        String token = jsonStringField(json, "app_token");
        if (!isJwtShape(token)) return null;
        return token;
    }

    /** Host-only cookie line for the YOMG WebView. Rejects anything that could break the header. */
    static String authorizationCookie(String appToken) {
        if (!isJwtShape(appToken)) {
            throw new IllegalArgumentException("app token is not a jwt");
        }
        return "CF_Authorization=" + appToken + "; Path=/; Secure; HttpOnly; SameSite=None";
    }

    private static boolean isJwtShape(String token) {
        if (token == null || token.length() < 8 || token.length() > 8192) return false;
        int dots = 0;
        for (int i = 0; i < token.length(); i++) {
            char c = token.charAt(i);
            if (c == '.') {
                dots++;
                continue;
            }
            boolean ok = (c >= 'A' && c <= 'Z')
                    || (c >= 'a' && c <= 'z')
                    || (c >= '0' && c <= '9')
                    || c == '-'
                    || c == '_';
            if (!ok) return false;
        }
        return dots == 2;
    }

    private static String jwtPayloadJson(String jwt) {
        if (jwt == null) return null;
        String[] parts = jwt.split("\\.");
        if (parts.length < 2) return null;
        try {
            byte[] decoded = Base64.getUrlDecoder().decode(pad(parts[1]));
            return new String(decoded, StandardCharsets.UTF_8);
        } catch (IllegalArgumentException error) {
            return null;
        }
    }

    private static String pad(String value) {
        int extra = value.length() % 4;
        if (extra == 0) return value;
        return value + "====".substring(extra);
    }

    static String jsonStringField(String json, String field) {
        if (json == null || field == null) return null;
        String key = "\"" + field + "\"";
        int at = json.indexOf(key);
        if (at < 0) return null;
        int colon = json.indexOf(':', at + key.length());
        if (colon < 0) return null;
        int quote = json.indexOf('"', colon + 1);
        if (quote < 0) return null;
        StringBuilder value = new StringBuilder();
        for (int i = quote + 1; i < json.length(); i++) {
            char c = json.charAt(i);
            if (c == '\\') {
                if (i + 1 >= json.length()) return null;
                value.append(json.charAt(++i));
                continue;
            }
            if (c == '"') return value.toString();
            if (c == '\n' || c == '\r') return null;
            value.append(c);
        }
        return null;
    }

    private static String[] pair(String key, String value) {
        return new String[] {key, value};
    }

    private static String form(List<String[]> pairs) {
        StringBuilder body = new StringBuilder();
        for (String[] pair : pairs) {
            if (body.length() > 0) body.append('&');
            body.append(queryEscape(pair[0])).append('=').append(queryEscape(pair[1]));
        }
        return body.toString();
    }

    /** Go {@code url.QueryEscape} for the characters this flow uses. */
    private static String queryEscape(String value) {
        try {
            return URLEncoder.encode(value, "UTF-8").replace("+", "%20");
        } catch (UnsupportedEncodingException error) {
            throw new IllegalStateException(error);
        }
    }

    private static URI httpUri(String url) {
        if (url == null || url.isBlank()) return null;
        try {
            URI uri = new URI(url.trim());
            String scheme = uri.getScheme();
            if (scheme == null) return null;
            String lowered = scheme.toLowerCase(Locale.ROOT);
            if (!lowered.equals("https") && !lowered.equals("http")) return null;
            return uri;
        } catch (URISyntaxException error) {
            return null;
        }
    }

    private static String hostOf(URI uri) {
        String host = uri.getHost();
        if (host == null || host.isBlank()) return null;
        return host.toLowerCase(Locale.ROOT);
    }
}
