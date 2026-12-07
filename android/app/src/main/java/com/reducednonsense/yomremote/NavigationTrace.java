package com.reducednonsense.yomremote;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Last navigation decisions for the in-app settings screen.
 * Each line is host + path and the decision. Query strings stay out,
 * because Access puts tokens there.
 */
final class NavigationTrace {
    static final int LIMIT = 50;

    private final ArrayDeque<String> newestFirst = new ArrayDeque<>();

    void record(String url, NavigationPolicy.Kind kind) {
        String decision = kind == null ? "UNKNOWN" : kind.name();
        newestFirst.addFirst(safeTarget(url) + " " + decision);
        while (newestFirst.size() > LIMIT) {
            newestFirst.removeLast();
        }
    }

    List<String> snapshot() {
        return new ArrayList<>(newestFirst);
    }

    String render() {
        if (newestFirst.isEmpty()) {
            return "No navigations yet.";
        }
        StringBuilder body = new StringBuilder();
        body.append("Newest first. Host and path only.");
        for (String line : newestFirst) {
            body.append('\n').append(line);
        }
        return body.toString();
    }

    static String safeTarget(String url) {
        if (url == null || url.isBlank()) return "(empty)";
        String trimmed = url.trim();
        String fallback = NavigationPolicy.browserFallback(trimmed);
        if (fallback == null && NavigationPolicy.isCloudflareHandoff(trimmed)) {
            return "cloudflare-app";
        }
        String candidate = fallback != null ? fallback : trimmed;
        try {
            URI uri = new URI(candidate);
            String host = uri.getHost();
            if (host == null || host.isBlank()) {
                return NavigationPolicy.isCloudflareHandoff(trimmed) ? "cloudflare-app" : "no-host";
            }
            String path = uri.getPath();
            if (path == null || path.isEmpty()) path = "/";
            return host.toLowerCase(Locale.ROOT) + path;
        } catch (URISyntaxException error) {
            return NavigationPolicy.isCloudflareHandoff(trimmed) ? "cloudflare-app" : "unparsed";
        }
    }
}
