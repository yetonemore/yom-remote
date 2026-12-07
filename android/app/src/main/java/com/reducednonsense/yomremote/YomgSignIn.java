package com.reducednonsense.yomremote;

import java.util.List;

/**
 * Sign-in is the stretch from the Access login page until YOMG itself
 * is on screen again. Unknown hosts stay in the app only during that stretch.
 */
final class YomgSignIn {
    private boolean active;

    boolean isActive() {
        return active;
    }

    void observe(String endpointId, String url, List<Endpoint> endpoints) {
        Endpoint current = find(endpointId, endpoints);
        if (!EndpointStore.isYomg(current)) {
            active = false;
            return;
        }
        if (url == null || url.isBlank()) return;
        if (NavigationPolicy.isAccessUrl(url) || NavigationPolicy.isYomgAccessPath(url)) {
            active = true;
            return;
        }
        if (NavigationPolicy.isYomgAppPage(url)) {
            active = false;
        }
    }

    private static Endpoint find(String endpointId, List<Endpoint> endpoints) {
        if (endpointId == null || endpoints == null) return null;
        for (Endpoint endpoint : endpoints) {
            if (endpointId.equals(endpoint.id)) return endpoint;
        }
        return null;
    }
}
