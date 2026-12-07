package com.reducednonsense.yomremote;

import android.graphics.Color;
import android.text.InputFilter;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import androidx.fragment.app.FragmentActivity;

/**
 * Native cover and settings for the local app lock. Web content stays underneath.
 */
final class AppLockChrome {
    private static final int COLOR_BG = Color.rgb(14, 15, 20);
    private static final int COLOR_PANEL = Color.rgb(23, 24, 33);
    private static final int COLOR_TEXT = Color.rgb(242, 242, 247);
    private static final int COLOR_MUTED = Color.rgb(166, 168, 181);

    interface Listener {
        void onUnlockPin(String pin);

        void onForgotPin();

        void onBiometric();

        void onRecoveryYomg();

        void onRecoveryPair();

        void onRecoveryBack();

        void onSettingsSave(
                boolean enabled,
                boolean biometric,
                AppLockGate.Timeout timeout,
                String newPin,
                boolean replacePin);

        void onSettingsClose();
    }

    private final FragmentActivity activity;
    private final Listener listener;
    private final LinearLayout lockRoot;
    private final TextView lockTitle;
    private final TextView lockBody;
    private final TextView lockMessage;
    private final EditText lockPin;
    private final Button unlockButton;
    private final Button biometricButton;
    private final Button forgotButton;
    private final Button yomgButton;
    private final Button pairButton;
    private final Button recoveryBackButton;
    private final LinearLayout settingsRoot;
    private final CheckBox enabledBox;
    private final CheckBox biometricBox;
    private final TextView biometricHint;
    private final EditText newPin;
    private final EditText confirmPin;
    private final TextView settingsMessage;
    private final Button[] timeoutButtons = new Button[AppLockGate.Timeout.values().length];
    private final ScrollView lockHolder;
    private final ScrollView settingsHolder;
    private AppLockGate.Timeout selectedTimeout = AppLockGate.Timeout.MIN_1;
    private boolean removePin;

    AppLockChrome(FragmentActivity activity, Listener listener) {
        this.activity = activity;
        this.listener = listener;
        lockRoot = buildLock();
        lockTitle = labeled(lockRoot, 0);
        lockBody = labeled(lockRoot, 1);
        lockMessage = labeled(lockRoot, 2);
        lockPin = (EditText) lockRoot.getChildAt(3);
        unlockButton = (Button) lockRoot.getChildAt(4);
        biometricButton = (Button) lockRoot.getChildAt(5);
        forgotButton = (Button) lockRoot.getChildAt(6);
        yomgButton = (Button) lockRoot.getChildAt(7);
        pairButton = (Button) lockRoot.getChildAt(8);
        recoveryBackButton = (Button) lockRoot.getChildAt(9);
        settingsRoot = buildSettings();
        enabledBox = (CheckBox) settingsRoot.getChildAt(1);
        biometricBox = (CheckBox) settingsRoot.getChildAt(2);
        biometricHint = (TextView) settingsRoot.getChildAt(3);
        newPin = (EditText) settingsRoot.getChildAt(6);
        confirmPin = (EditText) settingsRoot.getChildAt(7);
        settingsMessage = (TextView) settingsRoot.getChildAt(8);
        lockHolder = wrap(lockRoot, false);
        settingsHolder = wrap(settingsRoot, true);
    }

    View lockView() {
        return lockHolder;
    }

    View settingsView() {
        return settingsHolder;
    }

    boolean settingsVisible() {
        return settingsHolder.getVisibility() == View.VISIBLE;
    }

    void hideLock() {
        lockHolder.setVisibility(View.GONE);
    }

    void hideSettings() {
        settingsHolder.setVisibility(View.GONE);
        newPin.setText("");
        confirmPin.setText("");
        removePin = false;
        settingsMessage.setText("");
    }

    private ScrollView wrap(LinearLayout content, boolean hidden) {
        ScrollView scroller = new ScrollView(activity);
        scroller.setFillViewport(true);
        scroller.setBackgroundColor(COLOR_BG);
        scroller.setClickable(true);
        scroller.addView(content, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        if (hidden) scroller.setVisibility(View.GONE);
        return scroller;
    }

    void setMessage(String message) {
        lockMessage.setText(message == null ? "" : message);
    }

    void setUnlockBusy(boolean busy) {
        unlockButton.setEnabled(!busy);
        lockPin.setEnabled(!busy);
    }

    void settingsError(String message) {
        settingsMessage.setText(message == null ? "" : message);
    }

    void render(AppLockGate.State state, AppLockGate.Config config, boolean enrolled, String message) {
        lockHolder.setVisibility(View.VISIBLE);
        boolean waitingForSignIn = state != null
                && state.recovery == AppLockGate.Recovery.AWAITING_SIGN_IN;
        boolean unreadable = state != null && state.unreadable;
        boolean showRecovery = waitingForSignIn || (unreadable && !enrolled);
        lockTitle.setText(showRecovery ? "Forgot PIN" : "App lock");
        if (unreadable && !waitingForSignIn) {
            lockBody.setText("App lock data can't be read. Use biometric if it is enrolled, or sign in again to remove the lock. This does not happen on its own.");
        } else if (showRecovery) {
            lockBody.setText("Biometric is not enrolled on this phone. Sign in to YOMG again, or pair a bridge, to remove the app lock. This does not happen on its own.");
        } else if (state != null && state.pendingMachine != null) {
            lockBody.setText("Yom Remote is locked. The chat opens after you unlock.");
        } else {
            lockBody.setText("Yom Remote is locked.");
        }
        lockMessage.setText(message == null ? "" : message);
        boolean showPin = config != null && config.hasPin && state != null && !unreadable && !showRecovery;
        lockPin.setVisibility(showPin ? View.VISIBLE : View.GONE);
        unlockButton.setVisibility(showPin ? View.VISIBLE : View.GONE);
        lockPin.setEnabled(true);
        unlockButton.setEnabled(true);
        lockPin.setText("");
        boolean showBiometric = !waitingForSignIn && enrolled && state != null
                && (unreadable
                || state.recovery == AppLockGate.Recovery.BIOMETRIC
                || (config != null && config.biometric));
        biometricButton.setVisibility(showBiometric ? View.VISIBLE : View.GONE);
        forgotButton.setVisibility(showPin ? View.VISIBLE : View.GONE);
        int recoveryVisibility = (showRecovery || unreadable) ? View.VISIBLE : View.GONE;
        yomgButton.setVisibility(recoveryVisibility);
        pairButton.setVisibility(recoveryVisibility);
        recoveryBackButton.setVisibility(waitingForSignIn ? View.VISIBLE : View.GONE);
    }

    void showSettings(AppLockGate.Config config, boolean hasPin, boolean enrolled) {
        settingsHolder.setVisibility(View.VISIBLE);
        AppLockGate.Config shown = config == null ? AppLockGate.Config.off() : config;
        enabledBox.setChecked(shown.enabled);
        biometricBox.setEnabled(enrolled);
        biometricBox.setChecked(enrolled && shown.biometric);
        biometricHint.setText(enrolled
                ? "Fingerprint or face. The device PIN is the fallback."
                : "Enroll a fingerprint, face, or screen lock in Android settings to use this.");
        selectedTimeout = shown.timeout;
        removePin = false;
        newPin.setText("");
        confirmPin.setText("");
        settingsMessage.setText(hasPin ? "A PIN is set. Enter a new one to replace it." : "PIN is optional if biometric is on.");
        paintTimeouts();
    }

    private LinearLayout buildLock() {
        LinearLayout root = column();
        root.addView(title("App lock"));
        root.addView(body("Yom Remote is locked."));
        TextView message = body("");
        root.addView(message);
        EditText pin = pinField("App PIN");
        root.addView(pin, fieldParams());
        Button unlock = button("Unlock");
        unlock.setOnClickListener(view -> listener.onUnlockPin(pin.getText().toString()));
        root.addView(unlock, buttonParams());
        Button biometric = button("Use fingerprint or face");
        biometric.setOnClickListener(view -> listener.onBiometric());
        root.addView(biometric, buttonParams());
        Button forgot = button("Forgot PIN");
        forgot.setOnClickListener(view -> listener.onForgotPin());
        root.addView(forgot, buttonParams());
        Button yomg = button("Sign in to YOMG");
        yomg.setOnClickListener(view -> listener.onRecoveryYomg());
        root.addView(yomg, buttonParams());
        Button pair = button("Pair a bridge");
        pair.setOnClickListener(view -> listener.onRecoveryPair());
        root.addView(pair, buttonParams());
        Button back = button("Back");
        back.setOnClickListener(view -> listener.onRecoveryBack());
        root.addView(back, buttonParams());
        return root;
    }

    private LinearLayout buildSettings() {
        LinearLayout root = column();
        root.addView(title("App lock"));
        CheckBox enabled = new CheckBox(activity);
        enabled.setText("App lock");
        enabled.setTextColor(COLOR_TEXT);
        root.addView(enabled);
        CheckBox biometric = new CheckBox(activity);
        biometric.setText("Biometric");
        biometric.setTextColor(COLOR_TEXT);
        root.addView(biometric);
        root.addView(body(""));
        root.addView(body("Lock after the app has been in the background. Screenshots and Recents previews stay blocked while app lock is on."));
        LinearLayout choices = new LinearLayout(activity);
        choices.setOrientation(LinearLayout.VERTICAL);
        AppLockGate.Timeout[] values = AppLockGate.Timeout.values();
        for (int i = 0; i < values.length; i++) {
            AppLockGate.Timeout timeout = values[i];
            Button choice = button(timeout.label);
            choice.setOnClickListener(view -> {
                selectedTimeout = timeout;
                paintTimeouts();
            });
            timeoutButtons[i] = choice;
            choices.addView(choice, buttonParams());
        }
        root.addView(choices);
        EditText pin = pinField("New PIN, 4-8 digits");
        EditText again = pinField("Confirm PIN");
        root.addView(pin, fieldParams());
        root.addView(again, fieldParams());
        root.addView(body(""));
        Button remove = button("Remove PIN");
        remove.setOnClickListener(view -> {
            removePin = true;
            pin.setText("");
            again.setText("");
            settingsMessage.setText("PIN will be removed when you save.");
        });
        root.addView(remove, buttonParams());
        Button save = button("Save");
        save.setOnClickListener(view -> submitSettings());
        root.addView(save, buttonParams());
        Button close = button("Close");
        close.setOnClickListener(view -> listener.onSettingsClose());
        root.addView(close, buttonParams());
        return root;
    }

    private void submitSettings() {
        String first = newPin.getText().toString();
        String second = confirmPin.getText().toString();
        boolean typing = !first.isEmpty() || !second.isEmpty();
        if (typing) {
            if (!first.equals(second)) {
                settingsMessage.setText("Those PINs do not match.");
                return;
            }
            if (!PinHasher.validPin(first)) {
                settingsMessage.setText("Use 4 to 8 digits.");
                return;
            }
        }
        boolean replace = typing || removePin;
        String pin = typing ? first : null;
        listener.onSettingsSave(
                enabledBox.isChecked(),
                biometricBox.isChecked(),
                selectedTimeout,
                pin,
                replace);
    }

    private void paintTimeouts() {
        AppLockGate.Timeout[] values = AppLockGate.Timeout.values();
        for (int i = 0; i < timeoutButtons.length; i++) {
            timeoutButtons[i].setBackgroundColor(values[i] == selectedTimeout ? COLOR_PANEL : Color.TRANSPARENT);
        }
    }

    private LinearLayout column() {
        LinearLayout root = new LinearLayout(activity);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(COLOR_BG);
        root.setPadding(dp(24), dp(24), dp(24), dp(24));
        return root;
    }

    private TextView title(String text) {
        TextView view = new TextView(activity);
        view.setText(text);
        view.setTextColor(COLOR_TEXT);
        view.setTextSize(22);
        view.setPadding(0, 0, 0, dp(8));
        return view;
    }

    private TextView body(String text) {
        TextView view = new TextView(activity);
        view.setText(text);
        view.setTextColor(COLOR_MUTED);
        view.setTextSize(15);
        view.setPadding(0, dp(4), 0, dp(8));
        return view;
    }

    private EditText pinField(String hint) {
        EditText field = new EditText(activity);
        field.setHint(hint);
        field.setSingleLine(true);
        field.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_VARIATION_PASSWORD);
        field.setFilters(new InputFilter[]{
                new InputFilter.LengthFilter(8),
                (source, start, end, dest, dstart, dend) -> {
                    for (int i = start; i < end; i++) {
                        char c = source.charAt(i);
                        if (c < '0' || c > '9') return "";
                    }
                    return null;
                }
        });
        field.setTextColor(COLOR_TEXT);
        field.setHintTextColor(COLOR_MUTED);
        return field;
    }

    private Button button(String label) {
        Button button = new Button(activity);
        button.setText(label);
        button.setTextColor(COLOR_TEXT);
        button.setTextSize(15);
        button.setAllCaps(false);
        button.setBackgroundColor(Color.TRANSPARENT);
        button.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
        return button;
    }

    private LinearLayout.LayoutParams buttonParams() {
        return new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
    }

    private LinearLayout.LayoutParams fieldParams() {
        LinearLayout.LayoutParams params = buttonParams();
        params.topMargin = dp(8);
        return params;
    }

    private static TextView labeled(LinearLayout root, int index) {
        return (TextView) root.getChildAt(index);
    }

    private int dp(int value) {
        return Math.round(value * activity.getResources().getDisplayMetrics().density);
    }
}
