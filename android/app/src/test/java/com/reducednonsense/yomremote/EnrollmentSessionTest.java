package com.reducednonsense.yomremote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.util.Collections;
import javax.net.ssl.SSLHandshakeException;
import org.junit.Test;

public final class EnrollmentSessionTest {
    private static final Endpoint WORKSTATION = new Endpoint(
            "workstation-id", "Workstation", "http://127.0.0.2:8765");
    private static final Endpoint SERVER = new Endpoint(
            "server-id", "Server", "https://127.0.0.3");

    @Test
    public void pendingEnrollmentDoesNotJoinSpinnerOrReplaceWorkingMachine() {
        EnrollmentSession session = new EnrollmentSession(Collections.singletonList(WORKSTATION), WORKSTATION.id);
        session.beginPending(EndpointStore.create("Server", "https://127.0.0.3"));

        assertEquals(1, session.spinnerMachines().size());
        assertEquals(WORKSTATION.id, session.currentId());
        assertTrue(session.pairingVisible());
        assertNotNull(session.pairingTarget());
        assertEquals("https://127.0.0.3", session.pairingTarget().baseUrl);
        assertTrue(session.canCancel());
        assertTrue(session.canEditAddress());
        assertTrue(session.canForget());
    }

    @Test
    public void cancelPendingRestoresPreviousUsableMachine() {
        EnrollmentSession session = new EnrollmentSession(Collections.singletonList(WORKSTATION), WORKSTATION.id);
        session.beginPending(EndpointStore.create("Server", "https://127.0.0.3"));

        assertEquals(EnrollmentSession.BackResult.RETURN_TO_MACHINE, session.cancel());
        assertFalse(session.pairingVisible());
        assertEquals(WORKSTATION.id, session.currentId());
        assertEquals(1, session.spinnerMachines().size());
        assertNull(session.pairingTarget());
    }

    @Test
    public void backDuringPendingPairingReturnsToPreviousMachineNotExit() {
        EnrollmentSession session = new EnrollmentSession(Collections.singletonList(WORKSTATION), WORKSTATION.id);
        session.beginPending(EndpointStore.create("Server", "https://127.0.0.3"));

        assertEquals(EnrollmentSession.BackResult.RETURN_TO_MACHINE, session.back());
        assertEquals(WORKSTATION.id, session.currentId());
        assertFalse(session.pairingVisible());
    }

    @Test
    public void enrolledMachinesStaySwitchableWhileAnotherIsUnpaired() {
        EnrollmentSession session = new EnrollmentSession(java.util.Arrays.asList(WORKSTATION, SERVER), WORKSTATION.id);
        session.beginEnrolledPairing(SERVER.id);

        assertEquals(2, session.spinnerMachines().size());
        assertTrue(session.pairingVisible());
        assertTrue(session.canRemoveEnrolled());
        session.selectEnrolled(WORKSTATION.id);
        assertFalse(session.pairingVisible());
        assertEquals(WORKSTATION.id, session.currentId());
        assertEquals(2, session.spinnerMachines().size());
    }

    @Test
    public void backDuringEnrolledPairingReturnsToPreviousWorkingMachine() {
        EnrollmentSession session = new EnrollmentSession(java.util.Arrays.asList(WORKSTATION, SERVER), WORKSTATION.id);
        session.beginEnrolledPairing(SERVER.id);

        assertEquals(EnrollmentSession.BackResult.RETURN_TO_MACHINE, session.back());
        assertEquals(WORKSTATION.id, session.currentId());
        assertFalse(session.pairingVisible());
        assertEquals(2, session.spinnerMachines().size());
    }

    @Test
    public void unreachableFailureReenablesControlsAndDoesNotTrap() {
        EnrollmentSession session = new EnrollmentSession(Collections.singletonList(WORKSTATION), WORKSTATION.id);
        session.beginPending(EndpointStore.create("Server", "https://127.0.0.3"));
        session.markInFlight();
        session.fail(PairingResult.fromThrowable(new java.net.ConnectException("failed to connect")));

        assertTrue(session.controlsEnabled());
        assertFalse(session.inFlight());
        assertTrue(session.pairingVisible());
        assertEquals(WORKSTATION.id, session.currentId());
        assertEquals(1, session.spinnerMachines().size());
        assertEquals(PairingResult.Kind.UNREACHABLE, session.lastFailure().kind);
        assertTrue(session.lastFailure().offerEditAddress);
    }

    @Test
    public void tlsFailureOffersEditAndNeverSilentlyDowngradesHttps() {
        EnrollmentSession session = new EnrollmentSession(Collections.singletonList(WORKSTATION), WORKSTATION.id);
        Endpoint pending = EndpointStore.create("Server", "https://127.0.0.3");
        session.beginPending(pending);
        session.fail(PairingResult.fromThrowable(new SSLHandshakeException("untrusted")));

        assertEquals(PairingResult.Kind.TLS, session.lastFailure().kind);
        assertTrue(session.lastFailure().offerEditAddress);
        assertTrue(session.canEditAddress());
        assertEquals("https://127.0.0.3", session.pairingTarget().baseUrl);
        assertFalse(EndpointUrls.silentlyDowngradesHttps(
                "https://127.0.0.3", session.pairingTarget().baseUrl));
        assertTrue(session.controlsEnabled());
    }

    @Test
    public void successfulPendingEnrollmentThenSwitches() {
        EnrollmentSession session = new EnrollmentSession(Collections.singletonList(WORKSTATION), WORKSTATION.id);
        Endpoint pending = EndpointStore.create("Server", "http://127.0.0.3:8765");
        session.beginPending(pending);
        Endpoint committed = session.succeed();

        assertEquals(2, session.spinnerMachines().size());
        assertEquals(committed.id, session.currentId());
        assertFalse(session.pairingVisible());
        assertNull(session.pairingTarget());
    }
}
