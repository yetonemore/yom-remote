package com.reducednonsense.yomremote;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * Pairing/enroll state that cannot trap the app on an unreachable machine.
 * Pending candidates stay off the spinner until pairing succeeds.
 */
final class EnrollmentSession {
    enum BackResult {
        RETURN_TO_MACHINE,
        IGNORE
    }

    private final List<Endpoint> enrolled = new ArrayList<>();
    private String currentId;
    private String returnId;
    private Endpoint pending;
    private Endpoint enrolledPairing;
    private boolean pairingVisible;
    private boolean inFlight;
    private boolean controlsEnabled = true;
    private PairingResult lastFailure;

    EnrollmentSession(List<Endpoint> enrolled, String currentId) {
        if (enrolled != null) {
            this.enrolled.addAll(enrolled);
        }
        this.currentId = currentId;
        this.returnId = currentId;
    }

    List<Endpoint> spinnerMachines() {
        return Collections.unmodifiableList(new ArrayList<>(enrolled));
    }

    String currentId() {
        return currentId;
    }

    boolean pairingVisible() {
        return pairingVisible;
    }

    Endpoint pairingTarget() {
        if (pending != null) return pending;
        return enrolledPairing;
    }

    boolean canCancel() {
        return pairingVisible;
    }

    boolean canEditAddress() {
        return pairingVisible && pairingTarget() != null;
    }

    boolean canForget() {
        return pending != null;
    }

    boolean canRemoveEnrolled() {
        return enrolledPairing != null && pending == null;
    }

    boolean controlsEnabled() {
        return controlsEnabled;
    }

    boolean inFlight() {
        return inFlight;
    }

    PairingResult lastFailure() {
        return lastFailure;
    }

    void beginPending(Endpoint candidate) {
        pending = candidate;
        enrolledPairing = null;
        pairingVisible = true;
        inFlight = false;
        controlsEnabled = true;
        lastFailure = null;
        returnId = currentId;
    }

    void beginEnrolledPairing(String endpointId) {
        beginEnrolledPairing(endpointId, currentId);
    }

    void beginEnrolledPairing(String endpointId, String previousId) {
        Endpoint target = find(endpointId);
        if (target == null) return;
        pending = null;
        enrolledPairing = target;
        pairingVisible = true;
        inFlight = false;
        controlsEnabled = true;
        lastFailure = null;
        if (previousId != null && !previousId.equals(endpointId)) {
            returnId = previousId;
        } else if (returnId == null || returnId.equals(endpointId)) {
            returnId = firstOther(endpointId);
        }
        currentId = endpointId;
    }

    private String firstOther(String endpointId) {
        for (Endpoint endpoint : enrolled) {
            if (!endpoint.id.equals(endpointId)) return endpoint.id;
        }
        return endpointId;
    }

    void selectEnrolled(String endpointId) {
        Endpoint target = find(endpointId);
        if (target == null) return;
        currentId = endpointId;
        if (enrolledPairing != null && enrolledPairing.id.equals(endpointId)) {
            return;
        }
        hidePairingState();
    }

    BackResult cancel() {
        return dismissPairing();
    }

    BackResult back() {
        if (!pairingVisible) {
            return BackResult.IGNORE;
        }
        return dismissPairing();
    }

    void markInFlight() {
        inFlight = true;
        controlsEnabled = false;
    }

    void fail(PairingResult result) {
        inFlight = false;
        controlsEnabled = true;
        lastFailure = result;
        pairingVisible = true;
        if (pending != null) {
            currentId = returnId;
        }
    }

    Endpoint succeed() {
        Endpoint committed = pairingTarget();
        if (committed == null) return null;
        if (pending != null && find(pending.id) == null) {
            enrolled.add(pending);
        }
        currentId = committed.id;
        hidePairingState();
        return committed;
    }

    void replacePairingAddress(Endpoint replacement) {
        if (pending != null) {
            pending = replacement;
        } else if (enrolledPairing != null) {
            int index = indexOf(enrolledPairing.id);
            if (index >= 0) {
                enrolled.set(index, replacement);
            }
            enrolledPairing = replacement;
            currentId = replacement.id;
        }
    }

    void syncEnrolled(List<Endpoint> machines, String selectedId) {
        enrolled.clear();
        if (machines != null) enrolled.addAll(machines);
        currentId = selectedId;
        if (!pairingVisible) {
            returnId = selectedId;
        }
    }

    private BackResult dismissPairing() {
        currentId = returnId != null ? returnId : currentId;
        hidePairingState();
        return BackResult.RETURN_TO_MACHINE;
    }

    private void hidePairingState() {
        pending = null;
        enrolledPairing = null;
        pairingVisible = false;
        inFlight = false;
        controlsEnabled = true;
        lastFailure = null;
    }

    private Endpoint find(String endpointId) {
        if (endpointId == null) return null;
        for (Endpoint endpoint : enrolled) {
            if (endpoint.id.equals(endpointId)) return endpoint;
        }
        return null;
    }

    private int indexOf(String endpointId) {
        for (int i = 0; i < enrolled.size(); i++) {
            if (enrolled.get(i).id.equals(endpointId)) return i;
        }
        return -1;
    }
}
