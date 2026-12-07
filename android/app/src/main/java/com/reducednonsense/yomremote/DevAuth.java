package com.reducednonsense.yomremote;

import android.content.Context;
import android.content.pm.ApplicationInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.List;

/**
 * Debug-only LAN auto-login. Release APKs ship without {@code dev-auth.json}
 * and this becomes a no-op. Tokens never go in git.
 */
final class DevAuth {
    private DevAuth() {}

    /** Release builds pass false and never open {@code dev-auth.json}. */
    static boolean seedsFromFile(boolean debugBuild) {
        return debugBuild;
    }

    private static boolean debuggable(Context context) {
        ApplicationInfo info = context.getApplicationInfo();
        return info != null && (info.flags & ApplicationInfo.FLAG_DEBUGGABLE) != 0;
    }

    static void seed(Context context, List<Endpoint> endpoints, EndpointStore store, SecureTokenStore credentials) {
        // Release builds are not debuggable, so they never open dev-auth.json.
        if (context == null || !seedsFromFile(debuggable(context))) return;
        JSONArray machines = load(context);
        if (machines == null) return;
        boolean added = false;
        for (int i = 0; i < machines.length(); i++) {
            JSONObject row = machines.optJSONObject(i);
            if (row == null) continue;
            String name = row.optString("name", "").trim();
            String url = row.optString("baseUrl", "").trim();
            String token = row.optString("token", "").trim();
            if (url.isEmpty()) continue;
            Endpoint endpoint = findByUrl(endpoints, url);
            if (endpoint == null && !name.isEmpty()) {
                endpoint = findByName(endpoints, name);
                if (endpoint != null) {
                    try {
                        Endpoint replacement = new Endpoint(
                                endpoint.id, endpoint.name, EndpointUrls.normalize(url));
                        endpoints.set(endpoints.indexOf(endpoint), replacement);
                        endpoint = replacement;
                        added = true;
                    } catch (IllegalArgumentException ignored) {
                        endpoint = null;
                    }
                }
            }
            if (endpoint == null) {
                try {
                    endpoint = EndpointStore.create(name.isEmpty() ? url : name, url);
                    endpoints.add(endpoint);
                    added = true;
                } catch (IllegalArgumentException ignored) {
                    continue;
                }
            }
            if (!token.isEmpty()) {
                credentials.put(endpoint.id, token);
            }
            // Empty token leaves pairing required for that machine. Do not
            // pretend debug auto-login succeeded.
            added = true;
        }
        if (added) store.save(endpoints);
    }

    static boolean enabled(Context context) {
        return load(context) != null;
    }

    static String toolbarFixJs() {
        return "(function(){"
                + "if(window.__yomrAndroidToolbarFix)return;"
                + "window.__yomrAndroidToolbarFix=true;"
                + "var s=document.createElement('style');"
                + "s.textContent='"
                // No Stop rules here: the page owns Stop's look. A solid-red
                // !important override painted Stop as a red square (2026-10-02).
                + ".btn-btw{width:auto!important;min-width:var(--ctrl-h)!important;"
                + "padding:0 7px!important;font-size:.62rem!important;"
                + "white-space:nowrap!important;line-height:1!important;}'"
                + ";document.documentElement.appendChild(s);"
                + "})();";
    }

    private static Endpoint findByUrl(List<Endpoint> endpoints, String url) {
        for (Endpoint endpoint : endpoints) {
            if (EndpointUrls.sameOrigin(endpoint.baseUrl, url)) return endpoint;
        }
        return null;
    }

    private static Endpoint findByName(List<Endpoint> endpoints, String name) {
        for (Endpoint endpoint : endpoints) {
            if (endpoint.name.equalsIgnoreCase(name)) return endpoint;
        }
        return null;
    }

    private static JSONArray load(Context context) {
        try (InputStream stream = context.getAssets().open("dev-auth.json")) {
            ByteArrayOutputStream buffer = new ByteArrayOutputStream();
            byte[] chunk = new byte[2048];
            int read;
            while ((read = stream.read(chunk)) != -1) buffer.write(chunk, 0, read);
            JSONObject payload = new JSONObject(buffer.toString("UTF-8"));
            JSONArray machines = payload.optJSONArray("machines");
            return machines == null || machines.length() == 0 ? null : machines;
        } catch (Exception ignored) {
            return null;
        }
    }
}
