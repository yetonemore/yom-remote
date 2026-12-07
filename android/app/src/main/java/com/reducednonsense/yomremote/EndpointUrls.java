package com.reducednonsense.yomremote;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.Locale;

final class EndpointUrls {
    private EndpointUrls() {}

    static String normalize(String raw) {
        String candidate = raw == null ? "" : raw.trim();
        if (candidate.isEmpty()) {
            throw new IllegalArgumentException("Enter a machine URL.");
        }
        if (!candidate.contains("://")) {
            candidate = "https://" + candidate;
        }

        try {
            URI uri = new URI(candidate);
            String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
            if (!scheme.equals("https") && !scheme.equals("http")) {
                throw new IllegalArgumentException("Use an http:// or https:// URL.");
            }
            if (uri.getHost() == null || uri.getHost().isBlank()) {
                throw new IllegalArgumentException("The machine URL needs a host or IP address.");
            }
            if (uri.getUserInfo() != null || uri.getQuery() != null || uri.getFragment() != null) {
                throw new IllegalArgumentException("Use a base URL without credentials, query, or fragment.");
            }

            String path = uri.getPath();
            if (path == null || path.equals("/")) {
                path = "";
            } else {
                while (path.endsWith("/")) {
                    path = path.substring(0, path.length() - 1);
                }
            }
            return new URI(scheme, null, uri.getHost(), uri.getPort(), path, null, null).toASCIIString();
        } catch (URISyntaxException error) {
            throw new IllegalArgumentException("Enter a valid machine URL.");
        }
    }

    static String origin(String url) {
        try {
            URI uri = new URI(url);
            return new URI(uri.getScheme(), null, uri.getHost(), uri.getPort(), null, null, null)
                    .toASCIIString();
        } catch (URISyntaxException error) {
            throw new IllegalArgumentException("Invalid stored machine URL.", error);
        }
    }

    static String healthUrl(String baseUrl) {
        return origin(baseUrl) + "/health";
    }

    static String pairUrl(String baseUrl) {
        return origin(baseUrl) + "/pair";
    }

    static String authUrl(String baseUrl) {
        return origin(baseUrl) + "/auth";
    }

    static boolean silentlyDowngradesHttps(String original, String candidate) {
        if (original == null || candidate == null) return false;
        try {
            URI from = new URI(original);
            URI to = new URI(candidate);
            return "https".equalsIgnoreCase(from.getScheme())
                    && "http".equalsIgnoreCase(to.getScheme());
        } catch (URISyntaxException error) {
            return candidate.trim().toLowerCase(Locale.ROOT).startsWith("http://")
                    && original.trim().toLowerCase(Locale.ROOT).startsWith("https://");
        }
    }

    static boolean isChatPath(String url) {
        if (url == null || url.isEmpty()) return false;
        try {
            String path = new URI(url).getPath();
            return path != null && (path.equals("/c") || path.startsWith("/c/"));
        } catch (URISyntaxException error) {
            return url.contains("/c/");
        }
    }

    static boolean sameOrigin(String left, String right) {
        try {
            URI a = new URI(left);
            URI b = new URI(right);
            return equalsIgnoreCase(a.getScheme(), b.getScheme())
                    && equalsIgnoreCase(a.getHost(), b.getHost())
                    && effectivePort(a) == effectivePort(b);
        } catch (URISyntaxException error) {
            return false;
        }
    }

    private static boolean equalsIgnoreCase(String left, String right) {
        return left != null && right != null && left.equalsIgnoreCase(right);
    }

    private static int effectivePort(URI uri) {
        if (uri.getPort() >= 0) {
            return uri.getPort();
        }
        return "https".equalsIgnoreCase(uri.getScheme()) ? 443 : 80;
    }
}
