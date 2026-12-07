package com.reducednonsense.yomremote;

final class PairingResult {
    enum Kind {
        OK,
        TLS,
        UNREACHABLE,
        REJECTED_PIN,
        REJECTED_CREDENTIAL,
        RATE_LIMITED,
        UNSUPPORTED,
        FAILED
    }

    final boolean ok;
    final boolean pairingSupported;
    final boolean unauthorized;
    final boolean rateLimited;
    final String token;
    final String cookie;
    final String error;
    final Kind kind;
    final boolean offerEditAddress;

    PairingResult(
            boolean ok,
            boolean pairingSupported,
            boolean unauthorized,
            boolean rateLimited,
            String token,
            String cookie,
            String error) {
        this(ok, pairingSupported, unauthorized, rateLimited, token, cookie, error, deriveKind(ok, unauthorized, rateLimited, pairingSupported));
    }

    PairingResult(
            boolean ok,
            boolean pairingSupported,
            boolean unauthorized,
            boolean rateLimited,
            String token,
            String cookie,
            String error,
            Kind kind) {
        this.ok = ok;
        this.pairingSupported = pairingSupported;
        this.unauthorized = unauthorized;
        this.rateLimited = rateLimited;
        this.token = token == null ? "" : token;
        this.cookie = cookie == null ? "" : cookie;
        this.error = error == null ? "" : error;
        this.kind = kind == null ? Kind.FAILED : kind;
        this.offerEditAddress = this.kind == Kind.TLS || this.kind == Kind.UNREACHABLE;
    }

    boolean blockedByPhone() {
        return kind == Kind.UNREACHABLE
                && error.toLowerCase(java.util.Locale.ROOT).contains("blocked this address");
    }

    static boolean phoneBlocked(Throwable error) {
        Throwable current = error;
        while (current != null) {
            String message = current.getMessage();
            if (message != null) {
                String lower = message.toLowerCase(java.util.Locale.ROOT);
                if (lower.contains("cleartext") || lower.contains("network security policy")) {
                    return true;
                }
            }
            String type = current.getClass().getName().toLowerCase(java.util.Locale.ROOT);
            if (type.contains("cleartext") || type.contains("networksecurity")) {
                return true;
            }
            current = current.getCause();
        }
        return false;
    }

    static PairingResult fromThrowable(Throwable error) {
        if (phoneBlocked(error)) {
            return new PairingResult(
                    false, true, false, false, "", "",
                    "The phone blocked this address.",
                    Kind.UNREACHABLE);
        }
        Throwable current = error;
        while (current != null) {
            if (current instanceof javax.net.ssl.SSLException
                    || current instanceof java.security.cert.CertificateException) {
                return new PairingResult(
                        false, true, false, false, "", "",
                        "Certificate not trusted. Edit the address, or install this machine's CA. HTTPS is not changed automatically.",
                        Kind.TLS);
            }
            if (current instanceof java.net.SocketTimeoutException
                    || current instanceof java.net.ConnectException
                    || current instanceof java.net.UnknownHostException
                    || current instanceof java.net.NoRouteToHostException) {
                return new PairingResult(
                        false, true, false, false, "", "",
                        "Could not reach the machine.",
                        Kind.UNREACHABLE);
            }
            current = current.getCause();
        }
        return new PairingResult(
                false, true, false, false, "", "",
                "Could not reach the machine.",
                Kind.UNREACHABLE);
    }

    static PairingResult parse(int status, String body, String setCookie) {
        return parse(status, body, setCookie, false);
    }

    static PairingResult parseLogin(int status, String body, String setCookie) {
        return parse(status, body, setCookie, true);
    }

    private static PairingResult parse(int status, String body, String setCookie, boolean login) {
        String text = body == null ? "" : body;
        String cookie = cookieValue(setCookie);
        if (status == 429) {
            return new PairingResult(
                    false, true, false, true, "", cookie,
                    "Too many attempts. Wait a minute.", Kind.RATE_LIMITED);
        }
        // A saved token is rejected only by 401 or 403. Check this before the
        // HTML detector so an HTML error page is not treated as "try pairing".
        if (login && (status == 401 || status == 403)) {
            String rejected = jsonString(text, "error");
            if (rejected.isEmpty()) rejected = "Saved sign-in was rejected. Pair again.";
            return new PairingResult(
                    false, true, true, false, "", cookie, rejected, Kind.REJECTED_CREDENTIAL);
        }
        if (looksLikeHtml(text)) {
            return new PairingResult(
                    false, false, status == 401, false, "", cookie,
                    "This machine does not support PIN pairing yet.", Kind.UNSUPPORTED);
        }
        if (status >= 200 && status < 300) {
            String token = jsonString(text, "token");
            boolean ok = jsonFlagTrue(text, "ok") || !token.isEmpty() || !cookie.isEmpty();
            if (ok && (!token.isEmpty() || !cookie.isEmpty())) {
                return new PairingResult(true, true, false, false, token, cookie, "", Kind.OK);
            }
        }
        if (status == 404 || status == 405) {
            return new PairingResult(
                    false, false, false, false, "", cookie,
                    "This machine does not support PIN pairing yet.", Kind.UNSUPPORTED);
        }
        String error = jsonString(text, "error");
        if (status == 401) {
            if (error.isEmpty()) error = "Invalid or expired pairing code.";
            return new PairingResult(false, true, true, false, "", cookie, error, Kind.REJECTED_PIN);
        }
        if (error.isEmpty()) {
            error = "Pairing failed.";
        }
        return new PairingResult(false, true, false, false, "", cookie, error, Kind.FAILED);
    }

    private static Kind deriveKind(
            boolean ok, boolean unauthorized, boolean rateLimited, boolean pairingSupported) {
        if (ok) return Kind.OK;
        if (rateLimited) return Kind.RATE_LIMITED;
        if (!pairingSupported) return Kind.UNSUPPORTED;
        if (unauthorized) return Kind.REJECTED_PIN;
        return Kind.FAILED;
    }

    static String cookieValue(String setCookie) {
        if (setCookie == null || setCookie.isEmpty()) {
            return "";
        }
        String[] parts = setCookie.split(";");
        for (String part : parts) {
            String trimmed = part.trim();
            int eq = trimmed.indexOf('=');
            if (eq <= 0) continue;
            if (trimmed.substring(0, eq).trim().equals("ab_session")) {
                return trimmed.substring(eq + 1).trim();
            }
        }
        return "";
    }

    static boolean looksLikeHtml(String body) {
        String trimmed = body.trim();
        if (trimmed.isEmpty()) return false;
        String lower = trimmed.toLowerCase(java.util.Locale.ROOT);
        return lower.startsWith("<!doctype") || lower.startsWith("<html") || lower.contains("enter access token");
    }

    static boolean jsonFlagTrue(String body, String key) {
        String needle = "\"" + key + "\"";
        int index = body.indexOf(needle);
        if (index < 0) return false;
        int colon = body.indexOf(':', index + needle.length());
        if (colon < 0) return false;
        String rest = body.substring(colon + 1).trim();
        return rest.startsWith("true");
    }

    static String jsonString(String body, String key) {
        String needle = "\"" + key + "\"";
        int index = body.indexOf(needle);
        if (index < 0) return "";
        int colon = body.indexOf(':', index + needle.length());
        if (colon < 0) return "";
        int firstQuote = body.indexOf('"', colon + 1);
        if (firstQuote < 0) return "";
        StringBuilder value = new StringBuilder();
        for (int i = firstQuote + 1; i < body.length(); i++) {
            char ch = body.charAt(i);
            if (ch == '\\' && i + 1 < body.length()) {
                value.append(body.charAt(i + 1));
                i++;
                continue;
            }
            if (ch == '"') {
                return value.toString();
            }
            value.append(ch);
        }
        return "";
    }
}
