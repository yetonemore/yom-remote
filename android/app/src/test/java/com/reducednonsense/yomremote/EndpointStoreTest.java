package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import org.junit.Test;

public final class EndpointStoreTest {
    @Test
    public void addsYomgWithoutTouchingMachines() {
        Endpoint workstation = new Endpoint("workstation-id", "Workstation", EndpointStore.WORKSTATION_URL);
        Endpoint server = new Endpoint("server-id", "Server", EndpointStore.SERVER_URL);
        Endpoint laptop = new Endpoint("laptop-id", "Laptop", EndpointStore.LAPTOP_LAN_URL);
        List<Endpoint> rows = new ArrayList<>(Arrays.asList(workstation, server, laptop));

        assertTrue(EndpointStore.ensureYomgRow(rows));

        assertEquals(4, rows.size());
        assertSame(workstation, rows.get(0));
        assertSame(server, rows.get(1));
        assertSame(laptop, rows.get(2));
        Endpoint yomg = rows.get(3);
        assertEquals(EndpointStore.YOMG_ID, yomg.id);
        assertEquals("YOMG", yomg.name);
        assertEquals(EndpointStore.YOMG_URL, yomg.baseUrl);
        assertTrue(EndpointStore.isYomg(yomg));
        assertFalse(EndpointStore.isYomg(workstation));
        assertFalse(EndpointStore.isYomg(server));
        assertFalse(EndpointStore.isYomg(laptop));
        assertFalse(EndpointStore.ensureYomgRow(rows));
        assertEquals(4, rows.size());
    }

    @Test
    public void existingYomgOriginIsNotDuplicatedOrRenamed() {
        Endpoint existing = new Endpoint("custom-id", "YOMG", "https://gateway.example.com/home");
        List<Endpoint> rows = new ArrayList<>();
        rows.add(existing);

        assertFalse(EndpointStore.ensureYomgRow(rows));

        assertEquals(1, rows.size());
        assertSame(existing, rows.get(0));
        assertEquals("custom-id", rows.get(0).id);
    }
}
