package com.reducednonsense.yomremote;

import java.io.UnsupportedEncodingException;
import java.net.URLEncoder;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * Pure rules for the phase-1 phone listener. No Android types, so the
 * existing JVM unit tests can run them.
 *
 * <p>The foreground service type is {@code remoteMessaging}, not
 * {@code dataSync}. Android 15 limits a {@code dataSync} foreground service
 * to 6 hours a day. This listener has to stay up, and it carries turn
 * messages, so {@code remoteMessaging} is the type that matches the contract.
 */
final class NotifySession {
    static final String LISTENING = "Yom Remote is listening";
    static final String CHANNEL_TURNS = "turns";
    static final String CHANNEL_TURNS_NAME = "Turns";
    static final String CHANNEL_LISTENING = "listening";
    static final String CHANNEL_LISTENING_NAME = "Listening";
    static final String OPEN_TURN = "com.reducednonsense.yomremote.OPEN_TURN";
    static final String EXTRA_MACHINE = "machine_id";
    static final String EXTRA_PATH = "path";
    static final int MAX_FRAME_CHARS = 8192;
    static final int MAX_CATCHUP_CHARS = 65536;

    private static final Pattern SAFE_ID = Pattern.compile("^[A-Za-z0-9_-]{1,80}$");
    private static final Pattern SAFE_EVENT_ID = Pattern.compile("^[A-Za-z0-9_.:-]{1,180}$");
    private static final Pattern CHAT_PATH = Pattern.compile("^/c/[A-Za-z0-9_-]{1,80}$");
    private static final int SEEN_LIMIT = 200;

    private final LinkedHashSet<String> seen = new LinkedHashSet<>();

    static final class Event {
        final String id;
        final String kind;
        final String machineId;
        final String conversationId;
        final String runId;
        final String chatTitle;
        final String timestamp;
        final String path;

        Event(
                String id,
                String kind,
                String machineId,
                String conversationId,
                String runId,
                String chatTitle,
                String timestamp,
                String path) {
            this.id = id;
            this.kind = kind;
            this.machineId = machineId;
            this.conversationId = conversationId;
            this.runId = runId;
            this.chatTitle = chatTitle;
            this.timestamp = timestamp;
            this.path = path;
        }
    }

    static long backoffMs(int attempt) {
        int shift = Math.max(0, Math.min(attempt, 16));
        long delay = 1000L << shift;
        return Math.min(delay, 60_000L);
    }

    static String webSocketUrl(String baseUrl) {
        String https = httpsUrl(baseUrl, "/phone/v1/notify/ws", "");
        if (https == null) return null;
        return "wss://" + https.substring("https://".length());
    }

    static String eventsUrl(String baseUrl, String since) {
        String query = "";
        if (since != null && !since.isBlank()) {
            // encode(String, Charset) is API 33. minSdk is 26, and this runs
            // when the phone fetches missed notification events.
            query = "?since=" + encodeQuery(since);
        }
        return httpsUrl(baseUrl, "/phone/v1/notify/events", query);
    }

    /** Same form-encoding as {@code URLEncoder.encode(String, Charset)}, on API 26. */
    private static String encodeQuery(String value) {
        try {
            return URLEncoder.encode(value, "UTF-8");
        } catch (UnsupportedEncodingException ex) {
            throw new IllegalStateException("UTF-8 is required", ex);
        }
    }

    static String openUrl(String baseUrl, String path) {
        if (path == null || !CHAT_PATH.matcher(path).matches()) return null;
        try {
            return EndpointUrls.normalize(baseUrl) + path;
        } catch (IllegalArgumentException ex) {
            return null;
        }
    }

    static String notificationTitle(String machineName) {
        String name = machineName == null || machineName.isBlank() ? "this machine" : machineName.trim();
        return "Turn finished on " + name;
    }

    static String notificationText(Event event) {
        if (event == null || event.chatTitle == null) return "";
        return event.chatTitle;
    }

    static Endpoint matchMachine(String machineId, List<Endpoint> endpoints) {
        if (machineId == null || endpoints == null) return null;
        String want = machineId.trim().toLowerCase(Locale.ROOT);
        if (want.isEmpty()) return null;
        for (Endpoint endpoint : endpoints) {
            if (endpoint == null) continue;
            if (want.equals(endpoint.id.toLowerCase(Locale.ROOT))) return endpoint;
            if (want.equals(slug(endpoint.name))) return endpoint;
        }
        return null;
    }

    static Event parseFrame(String json) {
        if (json == null || json.length() > MAX_FRAME_CHARS) return null;
        Object root;
        try {
            root = JsonLite.parse(json);
        } catch (RuntimeException ex) {
            return null;
        }
        if (!(root instanceof Map<?, ?> map)) return null;
        Object nested = map.get("event");
        if (!(nested instanceof Map<?, ?>)
                && map.get("payload") instanceof Map<?, ?>
                && "notify.event".equals(map.get("type"))) {
            nested = map.get("payload");
        }
        if (nested instanceof Map<?, ?> event) return fromMap(event);
        return fromMap(map);
    }

    static List<Event> parseEvents(String json) {
        List<Event> events = new ArrayList<>();
        if (json == null || json.length() > MAX_CATCHUP_CHARS) return events;
        Object root;
        try {
            root = JsonLite.parse(json);
        } catch (RuntimeException ex) {
            return events;
        }
        Object rows = root;
        if (root instanceof Map<?, ?> map && map.get("events") instanceof List<?>) {
            rows = map.get("events");
        }
        if (!(rows instanceof List<?> list)) return events;
        for (Object item : list) {
            if (item instanceof Map<?, ?> map) {
                Event event = fromMap(map);
                if (event != null) events.add(event);
            }
        }
        return events;
    }

    /** True the first time this turn_finished id is seen. Other kinds do not ring. */
    boolean shouldPost(Event event) {
        if (event == null || !"turn_finished".equals(event.kind)) return false;
        if (!seen.add(event.id)) return false;
        while (seen.size() > SEEN_LIMIT) {
            seen.remove(seen.iterator().next());
        }
        return true;
    }

    static String laterTimestamp(String current, String candidate) {
        Instant left = parseInstant(current);
        Instant right = parseInstant(candidate);
        if (right == null) return current == null ? "" : current;
        if (left == null || right.isAfter(left)) return candidate;
        return current;
    }

    private static Event fromMap(Map<?, ?> raw) {
        String id = text(raw.get("id"));
        String kind = text(raw.get("kind"));
        String machineId = text(raw.get("machine_id"));
        String conversationId = text(raw.get("conversation_id"));
        String runId = text(raw.get("run_id"));
        String path = text(raw.get("path"));
        if (!SAFE_EVENT_ID.matcher(id).matches()) return null;
        if (!SAFE_ID.matcher(machineId).matches()) return null;
        if (!SAFE_ID.matcher(conversationId).matches()) return null;
        if (!SAFE_ID.matcher(runId).matches()) return null;
        if (!CHAT_PATH.matcher(path).matches()) return null;
        if (kind.isEmpty()) return null;
        String title = oneLine(text(raw.get("chat_title")));
        return new Event(id, kind, machineId, conversationId, runId, title, text(raw.get("ts")), path);
    }

    private static String httpsUrl(String baseUrl, String path, String query) {
        String normalized;
        try {
            normalized = EndpointUrls.normalize(baseUrl);
        } catch (IllegalArgumentException ex) {
            return null;
        }
        if (!normalized.startsWith("https://")) return null;
        int scheme = "https://".length();
        int slash = normalized.indexOf('/', scheme);
        String authority = slash < 0 ? normalized.substring(scheme) : normalized.substring(scheme, slash);
        if (authority.isEmpty()) return null;
        return "https://" + authority + path + query;
    }

    private static String slug(String name) {
        if (name == null) return "";
        return name.trim().toLowerCase(Locale.ROOT).replaceAll("[^a-z0-9]+", "-").replaceAll("^-|-$", "");
    }

    private static String text(Object value) {
        return value instanceof String ? ((String) value).trim() : "";
    }

    private static String oneLine(String value) {
        String collapsed = value.replace('\n', ' ').replace('\r', ' ').trim();
        return collapsed.length() > 80 ? collapsed.substring(0, 80) : collapsed;
    }

    private static Instant parseInstant(String value) {
        if (value == null || value.isBlank()) return null;
        try {
            return Instant.parse(value.trim());
        } catch (RuntimeException ex) {
            return null;
        }
    }
}
