package com.reducednonsense.yomremote;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.UUID;

final class EndpointStore {
    private static final String PREFS = "machines";
    private static final String KEY_ENDPOINTS = "endpoints_v1";
    private static final String KEY_SELECTED = "selected_v1";
    private static final String KEY_LAST_URL_PREFIX = "last_url_";
    static final String WORKSTATION_URL = "http://localhost:8765";
    static final String SERVER_URL = "https://server.example.net";
    static final String LAPTOP_URL = "https://laptop.example.net";
    static final String LAPTOP_LAN_URL = "https://laptop.localhost";
    /** Stable id so the YOMG profile survives upgrades and is not a machine row. */
    static final String YOMG_ID = "yomg";
    static final String YOMG_URL = "https://gateway.example.com";

    private final SharedPreferences preferences;

    EndpointStore(Context context) {
        preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    List<Endpoint> load() {
        if (!preferences.contains(KEY_ENDPOINTS)) {
            List<Endpoint> defaults = defaultEndpoints();
            save(defaults);
            return defaults;
        }

        List<Endpoint> endpoints = new ArrayList<>();
        try {
            JSONArray array = new JSONArray(preferences.getString(KEY_ENDPOINTS, "[]"));
            for (int index = 0; index < array.length(); index++) {
                JSONObject item = array.getJSONObject(index);
                endpoints.add(new Endpoint(
                        item.getString("id"),
                        item.getString("name"),
                        EndpointUrls.normalize(item.getString("baseUrl"))));
            }
        } catch (JSONException | IllegalArgumentException ignored) {
            // A damaged preference must not strand the app. Reset only endpoint
            // metadata; WebView profiles (and their auth cookies) remain intact.
            endpoints = defaultEndpoints();
            save(endpoints);
            return endpoints;
        }
        return ensureYomg(ensureLaptop(endpoints));
    }

    void save(List<Endpoint> endpoints) {
        JSONArray array = new JSONArray();
        for (Endpoint endpoint : endpoints) {
            JSONObject item = new JSONObject();
            try {
                item.put("id", endpoint.id);
                item.put("name", endpoint.name);
                item.put("baseUrl", endpoint.baseUrl);
            } catch (JSONException impossible) {
                throw new IllegalStateException(impossible);
            }
            array.put(item);
        }
        preferences.edit().putString(KEY_ENDPOINTS, array.toString()).apply();
    }

    String selectedId() {
        return preferences.getString(KEY_SELECTED, null);
    }

    void setSelectedId(String endpointId) {
        preferences.edit().putString(KEY_SELECTED, endpointId).apply();
    }

    String lastUrl(Endpoint endpoint) {
        String stored = preferences.getString(KEY_LAST_URL_PREFIX + endpoint.id, endpoint.baseUrl);
        return EndpointUrls.sameOrigin(stored, endpoint.baseUrl) ? stored : endpoint.baseUrl;
    }

    void setLastUrl(Endpoint endpoint, String url) {
        if (url != null && EndpointUrls.sameOrigin(url, endpoint.baseUrl)) {
            preferences.edit().putString(KEY_LAST_URL_PREFIX + endpoint.id, url).apply();
        }
    }

    void removeLastUrl(String endpointId) {
        preferences.edit().remove(KEY_LAST_URL_PREFIX + endpointId).apply();
    }

    static Endpoint create(String name, String baseUrl) {
        return new Endpoint(UUID.randomUUID().toString(), name.trim(), EndpointUrls.normalize(baseUrl));
    }

    private static List<Endpoint> defaultEndpoints() {
        List<Endpoint> endpoints = new ArrayList<>();
        endpoints.add(create("Workstation", WORKSTATION_URL));
        endpoints.add(create("Server", SERVER_URL));
        endpoints.add(create("Laptop", LAPTOP_LAN_URL));
        ensureYomgRow(endpoints);
        return endpoints;
    }

    /**
     * YOMG is an optional add-on. Append it once, after the machines, and
     * never rewrite Server, Laptop, or Workstation. A row that already points at the public
     * origin is left alone so its profile id stays put.
     */
    private List<Endpoint> ensureYomg(List<Endpoint> endpoints) {
        if (ensureYomgRow(endpoints)) {
            save(endpoints);
        }
        return endpoints;
    }

    static boolean ensureYomgRow(List<Endpoint> endpoints) {
        if (endpoints == null) return false;
        for (Endpoint endpoint : endpoints) {
            if (isYomg(endpoint)) return false;
        }
        endpoints.add(new Endpoint(YOMG_ID, "YOMG", YOMG_URL));
        return true;
    }

    static boolean isYomgOrigin(String url) {
        return url != null && EndpointUrls.sameOrigin(url, YOMG_URL);
    }

    static boolean isYomg(Endpoint endpoint) {
        return endpoint != null && (YOMG_ID.equals(endpoint.id) || isYomgOrigin(endpoint.baseUrl));
    }

    /** Same profile name MainActivity gives the YOMG WebView, so the listener sees its cookies. */
    static String profileName(String endpointId) {
        return "yomr_" + (endpointId == null ? "" : endpointId.replace("-", ""));
    }

    private List<Endpoint> ensureLaptop(List<Endpoint> endpoints) {
        for (Endpoint endpoint : endpoints) {
            if (isLaptop(endpoint)) {
                return endpoints;
            }
        }
        endpoints.add(create("Laptop", LAPTOP_LAN_URL));
        save(endpoints);
        return endpoints;
    }

    private static boolean isLaptop(Endpoint endpoint) {
        return "Laptop".equalsIgnoreCase(endpoint.name)
                || EndpointUrls.sameOrigin(endpoint.baseUrl, LAPTOP_URL)
                || EndpointUrls.sameOrigin(endpoint.baseUrl, LAPTOP_LAN_URL);
    }
}
