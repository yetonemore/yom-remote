package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.util.List;

import org.junit.Test;

public final class NotifySessionTest {
    private static final String EVENT = "{"
            + "\"id\":\"laptop:run1:turn_finished\","
            + "\"kind\":\"turn_finished\","
            + "\"machine_id\":\"laptop\","
            + "\"conversation_id\":\"c1cced27c2cd\","
            + "\"run_id\":\"run1\","
            + "\"chat_title\":\"Ship notes\","
            + "\"ts\":\"2026-10-24T02:30:00Z\","
            + "\"path\":\"/c/c1cced27c2cd\","
            + "\"reply\":\"secret reply body\""
            + "}";

    @Test
    public void phoneFramePostsOneTurnAndHidesTheReply() {
        String frame = "{\"type\":\"notify.event\",\"event\":" + EVENT + "}";
        NotifySession.Event event = NotifySession.parseFrame(frame);
        assertEquals("turn_finished", event.kind);
        assertEquals("Ship notes", NotifySession.notificationText(event));
        assertEquals("Turn finished on Laptop", NotifySession.notificationTitle("Laptop"));
        assertFalse(NotifySession.notificationText(event).contains("secret reply"));
        assertFalse(event.chatTitle.contains("secret"));

        NotifySession session = new NotifySession();
        assertTrue(session.shouldPost(event));
        assertFalse(session.shouldPost(event));
    }

    @Test
    public void bridgePayloadShapeIsAccepted() {
        NotifySession.Event event = NotifySession.parseFrame(
                "{\"type\":\"notify.event\",\"payload\":" + EVENT + "}");
        assertEquals("laptop", event.machineId);
        assertEquals("/c/c1cced27c2cd", event.path);
    }

    @Test
    public void otherKindsAndBadPathsDoNotRing() {
        NotifySession session = new NotifySession();
        NotifySession.Event failed = NotifySession.parseFrame(
                "{\"id\":\"laptop:run1:turn_failed\",\"kind\":\"turn_failed\","
                        + "\"machine_id\":\"laptop\",\"conversation_id\":\"abc\","
                        + "\"run_id\":\"run1\",\"path\":\"/c/abc\"}");
        assertFalse(session.shouldPost(failed));
        assertNull(NotifySession.parseFrame(
                "{\"id\":\"laptop:run1:turn_finished\",\"kind\":\"turn_finished\","
                        + "\"machine_id\":\"laptop\",\"conversation_id\":\"abc\","
                        + "\"run_id\":\"run1\",\"path\":\"/c/../etc\"}"));
        assertNull(NotifySession.openUrl("https://laptop.example.net", "/etc/passwd"));
        assertEquals(
                "https://laptop.example.net/c/abc",
                NotifySession.openUrl("https://laptop.example.net/", "/c/abc"));
    }

    @Test
    public void urlsStayOnTheSignedInHttpsOrigin() {
        assertEquals(
                "wss://gateway.example.com/phone/v1/notify/ws",
                NotifySession.webSocketUrl("https://gateway.example.com"));
        assertEquals(
                "https://gateway.example.com/phone/v1/notify/events?since=2026-10-24T02%3A30%3A00Z",
                NotifySession.eventsUrl("https://gateway.example.com/", "2026-10-24T02:30:00Z"));
        assertNull(NotifySession.webSocketUrl("http://127.0.0.4:8765"));
    }

    @Test
    public void sinceQueryEncodesPlusColonAndSpace() {
        // Same bytes as URLEncoder.encode(since, UTF-8): space is '+', '+' is %2B, ':' is %3A.
        String since = "2026-10-25 16:30:00+04:00";
        assertEquals(
                "https://gateway.example.com/phone/v1/notify/events?since=2026-10-25+16%3A30%3A00%2B04%3A00",
                NotifySession.eventsUrl("https://gateway.example.com/", since));
    }

    @Test
    public void backoffGrowsAndCaps() {
        assertEquals(1000L, NotifySession.backoffMs(0));
        assertEquals(2000L, NotifySession.backoffMs(1));
        assertEquals(60_000L, NotifySession.backoffMs(20));
    }

    @Test
    public void machineNameMatchesTheSlug() {
        Endpoint laptop = new Endpoint("uuid-1", "Laptop", "https://laptop.example.net");
        Endpoint workstation = new Endpoint("uuid-2", "Workstation", "http://127.0.0.2:8765");
        assertEquals(laptop, NotifySession.matchMachine("laptop", List.of(workstation, laptop)));
        assertEquals("Turn finished on Workstation", NotifySession.notificationTitle(
                NotifySession.matchMachine("workstation", List.of(workstation, laptop)).name));
    }

    @Test
    public void catchUpKeepsOrderAndAdvancesTheCursor() {
        String body = "{\"events\":[" + EVENT + ","
                + "{\"id\":\"laptop:run2:turn_finished\",\"kind\":\"turn_finished\","
                + "\"machine_id\":\"laptop\",\"conversation_id\":\"abc\","
                + "\"run_id\":\"run2\",\"chat_title\":\"\","
                + "\"ts\":\"2026-10-24T02:31:00Z\",\"path\":\"/c/abc\",\"prompt\":\"hidden\"}]}";
        List<NotifySession.Event> events = NotifySession.parseEvents(body);
        assertEquals(2, events.size());
        assertEquals("", events.get(1).chatTitle);
        assertFalse(events.get(1).chatTitle.contains("hidden"));
        String since = "";
        since = NotifySession.laterTimestamp(since, events.get(0).timestamp);
        since = NotifySession.laterTimestamp(since, events.get(1).timestamp);
        assertEquals("2026-10-24T02:31:00Z", since);
    }
}
