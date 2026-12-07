package com.reducednonsense.yomremote;

import android.app.AlertDialog;
import android.annotation.SuppressLint;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.PorterDuff;
import android.graphics.drawable.ColorDrawable;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Message;
import android.provider.Settings;
import android.text.InputFilter;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.ScrollView;
import android.webkit.CookieManager;
import android.webkit.SslErrorHandler;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.JavascriptInterface;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageButton;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.PopupMenu;
import android.widget.ProgressBar;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import androidx.activity.OnBackPressedCallback;
import androidx.fragment.app.FragmentActivity;
import androidx.webkit.ProfileStore;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

@SuppressLint({"SetJavaScriptEnabled", "SetTextI18n"})
@SuppressWarnings("deprecation")
public final class MainActivity extends FragmentActivity {
    private static final int FILE_CHOOSER_REQUEST = 4107;
    private static final int NOTIFY_PERMISSION = 4401;
    private static final String ANDROID_SHELL_JS =
            "(function(){"
                    + "if(window.__yomrAndroidFlow)return;"
                    + "window.__yomrAndroidFlow=true;"
                    + "function rewrite(){"
                    + "document.querySelectorAll('a[href][target=\"_blank\"]:not(.chat-link)').forEach(function(a){"
                    + "try{var u=new URL(a.getAttribute('href'),location.href);"
                    + "if(u.protocol==='http:'||u.protocol==='https:'){"
                    + "a.removeAttribute('target');a.removeAttribute('rel');}"
                    + "}catch(e){}});"
                    + "}"
                    + "rewrite();"
                    + "try{new MutationObserver(rewrite).observe(document.documentElement,{subtree:true,childList:true});}catch(e){}"
                    + "function hijack(formId,urlId){"
                    + "var form=document.getElementById(formId);var urlEl=document.getElementById(urlId);"
                    + "if(!form||!urlEl)return;"
                    + "form.addEventListener('submit',function(ev){"
                    + "var raw=(urlEl.value||'').trim();if(!raw)return;"
                    + "ev.preventDefault();ev.stopImmediatePropagation();"
                    + "if(!/^https?:\\/\\//i.test(raw))raw='https://'+raw;"
                    + "location.assign(raw);"
                    + "},true);}"
                    + "hijack('other-bridge-form','other-bridge-url');"
                    + "hijack('form-machine','fm-url');"
                    + "var form=document.getElementById('other-bridge-form');"
                    + "if(form&&!document.getElementById('yomr-android-machine-note')){"
                    + "var p=document.createElement('p');p.id='yomr-android-machine-note';"
                    + "p.style.cssText='color:#9aa6b8;font-size:13px;line-height:1.4;margin:8px 0 12px';"
                    + "p.textContent='On Android, adding a machine here enrolls it in the top bar and asks for pairing. Switching stays inside Yom Remote instead of the system browser.';"
                    + "form.parentNode.insertBefore(p,form);}"
                    + "})();";
    private static final int COLOR_BG = Color.rgb(14, 15, 20);
    private static final int COLOR_PANEL = Color.rgb(23, 24, 33);
    private static final int COLOR_TEXT = Color.rgb(242, 242, 247);
    private static final int COLOR_MUTED = Color.rgb(166, 168, 181);
    private static final int COLOR_ONLINE = Color.rgb(78, 211, 146);
    private static final int COLOR_OFFLINE = Color.rgb(255, 123, 123);
    private static final int COLOR_CONNECTING = Color.rgb(182, 174, 255);

    private final Map<String, WebView> webViews = new HashMap<>();
    private final Map<String, String> statusById = new HashMap<>();
    private final ExecutorService probes = Executors.newFixedThreadPool(4);
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final YomgSignIn yomgSignIn = new YomgSignIn();
    private final AccessBrowserSignIn accessBrowser = new AccessBrowserSignIn(probes, mainHandler);

    private EndpointStore store;
    private SecureTokenStore credentials;
    private final List<Endpoint> endpoints = new ArrayList<>();
    private String currentId;
    private LinearLayout topBar;
    private Spinner machineSpinner;
    private MachineAdapter machineAdapter;
    private ImageButton backButton;
    private ImageButton reloadIconButton;
    private ImageButton machinesIconButton;
    private ImageButton settingsIconButton;
    private TextView surfaceLabel;
    private TextView machineNameLabel;
    private ImageView machineStatusIcon;
    private TextView statusView;
    private ProgressBar progress;
    private FrameLayout webContainer;
    private View pairingOverlay;
    private TextView pairingTitle;
    private TextView pairingHint;
    private EditText pinInput;
    private EditText tokenFallbackInput;
    private TextView pairingMessage;
    private Button pairButton;
    private Button tokenButton;
    private Button pairingCancelButton;
    private Button pairingEditButton;
    private Button pairingForgetButton;
    private ValueCallback<Uri[]> pendingFileChooser;
    private boolean multiProfileSupported;
    private boolean pairingInFlight;
    private boolean showingReachFailure;
    private EnrollmentSession enrollment;
    private String previousWorkingId;
    private final NavigationTrace navigationTrace = new NavigationTrace();
    private boolean shellReady;
    private AppLockStore appLockStore;
    private AppLockChrome appLockChrome;
    private AppLockGate.Config appLockConfig = AppLockGate.Config.off();
    private AppLockGate.State appLockState = AppLockGate.coldStart(AppLockGate.Config.off(), 0, 0L);
    private PinHasher.Secret appLockSecret;
    private boolean lockReady;
    private boolean contentBooted;
    private boolean recoveryShowingYomg;
    private boolean recoveryBrowserVisible;
    private boolean recoveryPairing;
    private boolean biometricOffered;
    private boolean promptInFlight;
    private boolean pinVerifyInFlight;
    private boolean handlingLockNavigation;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        store = new EndpointStore(this);
        credentials = new SecureTokenStore(this);
        endpoints.addAll(store.load());
        DevAuth.seed(this, endpoints, store, credentials);
        multiProfileSupported = WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE);
        currentId = validSelectedId(store.selectedId());
        previousWorkingId = currentId;
        enrollment = new EnrollmentSession(endpoints, currentId);
        loadAppLock();
        applySecureFlag();

        FrameLayout shell = new FrameLayout(this);
        View content = buildLayout();
        shell.addView(content, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        appLockChrome = new AppLockChrome(this, new AppLockChrome.Listener() {
            @Override
            public void onUnlockPin(String pin) {
                submitAppLockPin(pin);
            }

            @Override
            public void onForgotPin() {
                beginForgotPin();
            }

            @Override
            public void onBiometric() {
                promptBiometric();
            }

            @Override
            public void onRecoveryYomg() {
                beginYomgRecovery();
            }

            @Override
            public void onRecoveryPair() {
                beginPairRecovery();
            }

            @Override
            public void onRecoveryBack() {
                stopYomgRecovery();
            }

            @Override
            public void onSettingsSave(
                    boolean enabled,
                    boolean biometric,
                    AppLockGate.Timeout timeout,
                    String newPin,
                    boolean replacePin) {
                saveAppLock(enabled, biometric, timeout, newPin, replacePin);
            }

            @Override
            public void onSettingsClose() {
                hideAppLockSettings();
            }
        });
        shell.addView(appLockChrome.lockView(), new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        shell.addView(appLockChrome.settingsView(), new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        appLockChrome.hideLock();
        setContentView(shell);
        applySecureFlag();
        applySystemInsets(shell);
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                if (!handleBack()) {
                    setEnabled(false);
                    getOnBackPressedDispatcher().onBackPressed();
                    setEnabled(true);
                }
            }
        });
        refreshMachineList();

        if (!multiProfileSupported) {
            if (appLockState.locked) presentLock(null);
            else showUnsupportedWebView();
            return;
        }
        shellReady = true;
        startTurnListener();
        if (appLockState.locked) {
            presentLock(null);
            maybeOfferBiometric();
            openTurnFromIntent(getIntent());
            return;
        }
        bootContent();
        openTurnFromIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        syncLockForForeground();
        openTurnFromIntent(intent);
    }

    @Override
    protected void onStart() {
        super.onStart();
        syncLockForForeground();
    }

    @Override
    protected void onStop() {
        if (lockReady) {
            appLockState = AppLockGate.onBackground(appLockState, System.currentTimeMillis());
        }
        super.onStop();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode == NOTIFY_PERMISSION
                && results.length > 0
                && results[0] == PackageManager.PERMISSION_GRANTED) {
            TurnNotifyService.start(this);
        }
    }

    private void startTurnListener() {
        if (!notificationsAllowed()) {
            if (Build.VERSION.SDK_INT >= 33) {
                requestPermissions(
                        new String[]{android.Manifest.permission.POST_NOTIFICATIONS},
                        NOTIFY_PERMISSION);
            }
            return;
        }
        TurnNotifyService.start(this);
    }

    private boolean notificationsAllowed() {
        if (Build.VERSION.SDK_INT < 33) return true;
        return checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                == PackageManager.PERMISSION_GRANTED;
    }

    private void openTurnFromIntent(Intent intent) {
        if (!shellReady || intent == null || !NotifySession.OPEN_TURN.equals(intent.getAction())) {
            return;
        }
        Endpoint endpoint = NotifySession.matchMachine(
                intent.getStringExtra(NotifySession.EXTRA_MACHINE), endpoints);
        if (endpoint == null) return;
        String url = NotifySession.openUrl(endpoint.baseUrl, intent.getStringExtra(NotifySession.EXTRA_PATH));
        if (url == null) return;
        if (appLockState.locked) {
            appLockState = AppLockGate.rememberClosedTarget(appLockState, endpoint.id, intent.getStringExtra(NotifySession.EXTRA_PATH));
            presentLock(null);
            return;
        }
        selectEndpoint(endpoint.id, url);
    }

    private View buildLayout() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(COLOR_BG);

        LinearLayout toolbar = new LinearLayout(this);
        topBar = toolbar;
        toolbar.setGravity(Gravity.CENTER_VERTICAL);
        toolbar.setPadding(dp(12), dp(7), dp(8), dp(6));
        toolbar.setBackgroundColor(COLOR_PANEL);

        machineSpinner = new Spinner(this, Spinner.MODE_DROPDOWN);
        machineAdapter = new MachineAdapter();
        machineSpinner.setAdapter(machineAdapter);
        machineSpinner.setOnItemSelectedListener(new AdapterView.OnItemSelectedListener() {
            @Override
            public void onItemSelected(AdapterView<?> parent, View view, int position, long id) {
                if (position >= 0 && position < endpoints.size()) {
                    String selectedId = endpoints.get(position).id;
                    if (!selectedId.equals(currentId) || currentWebView() == null) {
                        selectEndpoint(selectedId);
                    }
                }
            }

            @Override
            public void onNothingSelected(AdapterView<?> parent) {}
        });
        machineSpinner.setVisibility(View.GONE);
        toolbar.addView(machineSpinner, new LinearLayout.LayoutParams(0, dp(1)));

        backButton = iconButton(R.drawable.ic_back, "Back to chats");
        backButton.setOnClickListener(view -> goBackToChats());
        backButton.setVisibility(View.GONE);
        toolbar.addView(backButton, iconParams());

        surfaceLabel = new TextView(this);
        surfaceLabel.setTextColor(COLOR_TEXT);
        surfaceLabel.setTextSize(16);
        surfaceLabel.setSingleLine(true);
        surfaceLabel.setVisibility(View.GONE);
        toolbar.addView(surfaceLabel, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        machineNameLabel = new TextView(this);
        machineNameLabel.setTextColor(COLOR_TEXT);
        machineNameLabel.setTextSize(16);
        machineNameLabel.setSingleLine(true);
        machineNameLabel.setPadding(dp(4), 0, dp(4), 0);
        toolbar.addView(machineNameLabel, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        machineStatusIcon = new ImageView(this);
        machineStatusIcon.setImageResource(R.drawable.ic_monitor_online);
        machineStatusIcon.setPadding(dp(6), dp(10), dp(10), dp(10));
        machineStatusIcon.setContentDescription("Machine status");
        toolbar.addView(machineStatusIcon, new LinearLayout.LayoutParams(dp(40), dp(48)));

        View spacer = new View(this);
        toolbar.addView(spacer, new LinearLayout.LayoutParams(0, dp(1), 1f));

        reloadIconButton = iconButton(R.drawable.ic_reload, "Reload");
        reloadIconButton.setOnClickListener(view -> reloadCurrent());
        toolbar.addView(reloadIconButton, iconParams());

        machinesIconButton = iconButton(R.drawable.ic_machines, "Machines");
        machinesIconButton.setOnClickListener(this::showMachineMenu);
        toolbar.addView(machinesIconButton, iconParams());

        settingsIconButton = iconButton(R.drawable.ic_settings, "Settings");
        settingsIconButton.setOnClickListener(this::showShellMenu);
        toolbar.addView(settingsIconButton, iconParams());
        toolbar.setVisibility(View.GONE);
        root.addView(toolbar, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        LinearLayout statusRow = new LinearLayout(this);
        statusRow.setVisibility(View.GONE);
        statusRow.setGravity(Gravity.CENTER_VERTICAL);
        statusRow.setPadding(dp(16), 0, dp(16), 0);
        statusRow.setBackgroundColor(COLOR_PANEL);

        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleSmall);
        progress.setIndeterminate(true);
        statusRow.addView(progress, new LinearLayout.LayoutParams(dp(18), dp(18)));

        statusView = new TextView(this);
        statusView.setTextColor(COLOR_CONNECTING);
        statusView.setTextSize(12);
        statusView.setPadding(dp(8), 0, 0, dp(6));
        statusView.setOnClickListener(view -> reloadCurrent());
        statusRow.addView(statusView, new LinearLayout.LayoutParams(0, dp(26), 1f));
        root.addView(statusRow);

        FrameLayout stage = new FrameLayout(this);
        stage.setBackgroundColor(COLOR_BG);
        webContainer = new FrameLayout(this);
        webContainer.setBackgroundColor(COLOR_BG);
        stage.addView(webContainer, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        pairingOverlay = buildPairingOverlay();
        pairingOverlay.setVisibility(View.GONE);
        stage.addView(pairingOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        root.addView(stage, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));
        return root;
    }

    private void applySystemInsets(View root) {
        root.setOnApplyWindowInsetsListener((view, insets) -> {
            int left;
            int top;
            int right;
            int bottom;
            if (Build.VERSION.SDK_INT >= 30) {
                int types = WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout();
                android.graphics.Insets bars = insets.getInsets(types);
                left = bars.left;
                top = 0;
                right = bars.right;
                bottom = bars.bottom;
            } else {
                left = insets.getSystemWindowInsetLeft();
                top = 0;
                right = insets.getSystemWindowInsetRight();
                bottom = insets.getSystemWindowInsetBottom();
            }
            view.setPadding(left, top, right, bottom);
            if (Build.VERSION.SDK_INT >= 30) {
                return WindowInsets.CONSUMED;
            }
            return insets.replaceSystemWindowInsets(0, 0, 0, 0);
        });
        root.requestApplyInsets();
    }

    private View buildPairingOverlay() {
        LinearLayout overlay = new LinearLayout(this);
        overlay.setOrientation(LinearLayout.VERTICAL);
        overlay.setBackgroundColor(COLOR_BG);
        overlay.setPadding(dp(24), dp(24), dp(24), dp(24));
        overlay.setGravity(Gravity.CENTER_HORIZONTAL);
        overlay.setClickable(true);

        LinearLayout actions = new LinearLayout(this);
        actions.setOrientation(LinearLayout.HORIZONTAL);
        pairingCancelButton = toolbarButton("Cancel");
        pairingCancelButton.setOnClickListener(view -> cancelPairing());
        actions.addView(pairingCancelButton, new LinearLayout.LayoutParams(0, dp(40), 1f));
        pairingEditButton = toolbarButton("Edit address");
        pairingEditButton.setOnClickListener(view -> editPairingAddress());
        actions.addView(pairingEditButton, new LinearLayout.LayoutParams(0, dp(40), 1f));
        pairingForgetButton = toolbarButton("Forget");
        pairingForgetButton.setOnClickListener(view -> {
            if (showingReachFailure) {
                retrySavedSignIn();
                return;
            }
            forgetPairingMachine();
        });
        actions.addView(pairingForgetButton, new LinearLayout.LayoutParams(0, dp(40), 1f));
        overlay.addView(actions, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        pairingTitle = new TextView(this);
        pairingTitle.setTextColor(COLOR_TEXT);
        pairingTitle.setTextSize(20);
        pairingTitle.setPadding(0, dp(16), 0, dp(8));
        overlay.addView(pairingTitle);

        pairingHint = new TextView(this);
        pairingHint.setTextColor(COLOR_MUTED);
        pairingHint.setTextSize(14);
        pairingHint.setPadding(0, 0, 0, dp(16));
        overlay.addView(pairingHint);

        pinInput = new EditText(this);
        pinInput.setHint("8-digit pairing code");
        pinInput.setSingleLine(true);
        pinInput.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
        pinInput.setFilters(new InputFilter[]{new InputFilter.LengthFilter(8)});
        pinInput.setTextColor(COLOR_TEXT);
        pinInput.setHintTextColor(COLOR_MUTED);
        overlay.addView(pinInput, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        pairButton = toolbarButton("Pair this machine");
        pairButton.setBackgroundColor(COLOR_PANEL);
        pairButton.setOnClickListener(view -> submitPairingCode());
        LinearLayout.LayoutParams pairParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(44));
        pairParams.topMargin = dp(12);
        overlay.addView(pairButton, pairParams);

        tokenFallbackInput = new EditText(this);
        tokenFallbackInput.setHint("Or paste the access token once");
        tokenFallbackInput.setSingleLine(true);
        tokenFallbackInput.setInputType(
                android.text.InputType.TYPE_CLASS_TEXT | android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD);
        tokenFallbackInput.setTextColor(COLOR_TEXT);
        tokenFallbackInput.setHintTextColor(COLOR_MUTED);
        LinearLayout.LayoutParams tokenParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        tokenParams.topMargin = dp(20);
        overlay.addView(tokenFallbackInput, tokenParams);

        tokenButton = toolbarButton("Save access token");
        tokenButton.setBackgroundColor(COLOR_PANEL);
        tokenButton.setOnClickListener(view -> submitFallbackToken());
        LinearLayout.LayoutParams tokenButtonParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(44));
        tokenButtonParams.topMargin = dp(12);
        overlay.addView(tokenButton, tokenButtonParams);

        pairingMessage = new TextView(this);
        pairingMessage.setTextColor(COLOR_MUTED);
        pairingMessage.setTextSize(13);
        pairingMessage.setPadding(0, dp(16), 0, 0);
        overlay.addView(pairingMessage);
        ScrollView scroller = new ScrollView(this);
        scroller.setFillViewport(true);
        scroller.setClickable(true);
        scroller.addView(overlay, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        return scroller;
    }

    private Button toolbarButton(String label) {
        Button button = new Button(this);
        button.setText(label);
        button.setTextColor(COLOR_TEXT);
        button.setTextSize(12);
        button.setAllCaps(false);
        button.setMinWidth(0);
        button.setMinimumWidth(0);
        button.setPadding(dp(10), 0, dp(10), 0);
        button.setBackgroundColor(Color.TRANSPARENT);
        return button;
    }

    private ImageButton iconButton(int drawable, String description) {
        ImageButton button = new ImageButton(this);
        button.setImageResource(drawable);
        button.setBackgroundColor(Color.TRANSPARENT);
        button.setColorFilter(COLOR_TEXT, PorterDuff.Mode.SRC_IN);
        button.setContentDescription(description);
        button.setPadding(dp(10), dp(10), dp(10), dp(10));
        return button;
    }

    private LinearLayout.LayoutParams iconParams() {
        return new LinearLayout.LayoutParams(dp(44), dp(48));
    }

    private void goBackToChats() {
        WebView webView = currentWebView();
        if (webView == null) return;
        Endpoint endpoint = endpointById(currentId);
        if (endpoint != null) {
            webView.loadUrl(EndpointUrls.origin(endpoint.baseUrl) + "/");
        } else if (webView.canGoBack()) {
            webView.goBack();
        }
    }

    private void openWebSettingsOrChatMenu() {
        WebView webView = currentWebView();
        if (webView == null) return;
        webView.evaluateJavascript(
                "(function(){"
                        + "var settings=document.querySelector('[aria-label=\"Settings\"], [title=\"Settings\"]');"
                        + "if(settings){settings.click();return 'settings';}"
                        + "var chat=document.querySelector('[aria-label=\"Chat menu\"], [title=\"Chat menu\"]');"
                        + "if(chat){chat.click();return 'chat';}"
                        + "if(typeof openModal==='function'){openModal('settings-modal');return 'modal';}"
                        + "return 'none';"
                        + "})();",
                null);
    }

    private void updateChrome(String url) {
        boolean chat = EndpointUrls.isChatPath(url);
        if (backButton != null) backButton.setVisibility(chat ? View.VISIBLE : View.GONE);
        if (surfaceLabel != null) surfaceLabel.setVisibility(chat ? View.VISIBLE : View.GONE);
        if (machineNameLabel != null) {
            machineNameLabel.setVisibility(chat ? View.GONE : View.VISIBLE);
            Endpoint endpoint = endpointById(currentId);
            machineNameLabel.setText(endpoint != null ? endpoint.name : "");
        }
        if (!chat && surfaceLabel != null) surfaceLabel.setText("");
        tintMachineIcon();
        syncTopBar();
    }

    /**
     * Machine pages keep the native bar hidden. YOMG has no machine chips of
     * its own, so the bar is shown only there, with the name YOMG, to switch
     * back. The gear opens page settings or the navigation trace, and App lock.
     */
    private void syncTopBar() {
        if (topBar == null) return;
        boolean addon = EndpointStore.isYomg(endpointById(currentId));
        topBar.setVisibility(addon ? View.VISIBLE : View.GONE);
        if (settingsIconButton != null) {
            settingsIconButton.setVisibility(View.VISIBLE);
            settingsIconButton.setContentDescription("Settings");
        }
    }

    private void tintMachineIcon() {
        if (machineStatusIcon == null) return;
        boolean pairing = pairingOverlay != null
                && pairingOverlay.getVisibility() == View.VISIBLE
                && !showingReachFailure;
        String status = statusById.getOrDefault(currentId, "connecting");
        int drawable = R.drawable.ic_monitor_offline;
        if (pairing || "tls".equals(status)) {
            drawable = R.drawable.ic_monitor_auth;
        } else if ("online".equals(status)) {
            drawable = R.drawable.ic_monitor_online;
        } else if ("offline".equals(status) || "unreachable".equals(status)) {
            drawable = R.drawable.ic_monitor_disconnected;
        }
        machineStatusIcon.setColorFilter(null);
        machineStatusIcon.setImageResource(drawable);
    }

    private void readSurfaceTitle(WebView view) {
        view.evaluateJavascript(
                "(function(){var e=document.querySelector('.chat-title-surface');return e?e.textContent.trim():'';})();",
                value -> {
                    if (surfaceLabel == null) return;
                    if (value == null || value.equals("null") || value.equals("\"\"")) {
                        surfaceLabel.setText("");
                        return;
                    }
                    String text = value;
                    if (text.length() >= 2 && text.startsWith("\"") && text.endsWith("\"")) {
                        text = text.substring(1, text.length() - 1);
                    }
                    surfaceLabel.setText(text.replace("\\\"", "\""));
                });
    }

    private void refreshMachineList() {
        machineAdapter.notifyDataSetChanged();
        int selected = indexOf(currentId);
        if (selected >= 0) {
            machineSpinner.setSelection(selected, false);
        }
    }

    private void selectEndpoint(String endpointId) {
        selectEndpoint(endpointId, null);
    }

    private void selectEndpoint(String endpointId, String requestedUrl) {
        Endpoint endpoint = endpointById(endpointId);
        if (endpoint == null || !multiProfileSupported) {
            return;
        }

        boolean accessHandoff = requestedUrl != null
                && EndpointStore.isYomg(endpoint)
                && NavigationPolicy.isAccessUrl(requestedUrl);
        // Access URLs carry one-time secrets in the query. Do not store them.
        if (requestedUrl != null
                && !accessHandoff
                && EndpointUrls.sameOrigin(requestedUrl, endpoint.baseUrl)) {
            store.setLastUrl(endpoint, requestedUrl);
        }

        Endpoint previous = endpointById(currentId);
        WebView previousView = currentWebView();
        if (previous != null && !previous.id.equals(endpoint.id)) {
            previousWorkingId = previous.id;
            if (previousView != null) {
                store.setLastUrl(previous, previousView.getUrl());
                previousView.onPause();
            }
        }

        currentId = endpoint.id;
        enrollment.selectEnrolled(endpoint.id);
        store.setSelectedId(currentId);
        webContainer.removeAllViews();

        WebView webView = webViews.get(endpoint.id);
        if (webView == null) {
            webView = createWebView(endpoint);
            webViews.put(endpoint.id, webView);
        }
        webContainer.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        webView.onResume();
        updateChrome(webView.getUrl());

        if (webView.getUrl() == null) {
            setStatus(endpoint.id, "connecting");
            if (accessHandoff) {
                hidePairing();
                webView.loadUrl(requestedUrl);
            } else {
                authenticateThenLoad(endpoint, webView, previousWorkingId);
            }
        } else {
            hidePairing();
            if (accessHandoff) {
                webView.loadUrl(requestedUrl);
            } else if (requestedUrl != null
                    && EndpointUrls.sameOrigin(requestedUrl, endpoint.baseUrl)
                    && !requestedUrl.equals(webView.getUrl())) {
                webView.loadUrl(requestedUrl);
            }
            showCurrentStatus();
        }
        refreshMachineList();
    }

    private void enrollFromNavigation(NavigationPolicy.Decision decision) {
        if (decision.baseUrl == null || decision.baseUrl.isEmpty()) {
            launchViewIntent(decision.url);
            return;
        }
        for (Endpoint endpoint : endpoints) {
            if (EndpointUrls.sameOrigin(decision.baseUrl, endpoint.baseUrl)) {
                selectEndpoint(endpoint.id, decision.url);
                return;
            }
        }
        String name = decision.suggestedName == null || decision.suggestedName.isBlank()
                ? "Yom Remote"
                : decision.suggestedName;
        Endpoint created = EndpointStore.create(name, decision.baseUrl);
        if (decision.url != null && EndpointUrls.sameOrigin(decision.url, created.baseUrl)) {
            store.setLastUrl(created, decision.url);
        }
        previousWorkingId = currentId;
        enrollment.beginPending(created);
        showPairing(created);
        Toast.makeText(
                        this,
                        "Pair " + created.name + " to add it. Cancel keeps " + currentName() + ".",
                        Toast.LENGTH_LONG)
                .show();
    }

    private String currentName() {
        Endpoint endpoint = endpointById(currentId);
        return endpoint == null ? "the current machine" : endpoint.name;
    }

    private void authenticateThenLoad(Endpoint endpoint, WebView webView, String returnId) {
        if (EndpointStore.isYomg(endpoint)) {
            // YOMG signs the owner in on its own page. No bridge pairing, and a
            // failure here must not block Server, Laptop, or Workstation.
            hidePairing();
            webView.loadUrl(store.lastUrl(endpoint));
            return;
        }
        String token = credentials.get(endpoint.id);
        if (token.isEmpty()) {
            enrollment.beginEnrolledPairing(endpoint.id, returnId);
            showPairing(endpoint);
            return;
        }
        hidePairing();
        probes.execute(() -> {
            PairingResult result = PairingClient.login(endpoint.baseUrl, token);
            mainHandler.post(() -> {
                if (!endpoint.id.equals(currentId) || webViews.get(endpoint.id) != webView) {
                    return;
                }
                applySavedSignIn(endpoint, webView, returnId, result);
            });
        });
    }

    /**
     * A saved token is removed only when the bridge rejects it. A blocked
     * address or a machine that cannot be reached keeps the token and does
     * not open the pairing screen.
     */
    private void applySavedSignIn(Endpoint endpoint, WebView webView, String returnId, PairingResult result) {
        SavedSignIn decision = SavedSignIn.afterLogin(endpoint.name, result);
        if (decision.connect) {
            showingReachFailure = false;
            setPairingEntryVisible(true);
            hidePairing();
            applySessionCookie(endpoint, webView, result.cookie);
            webView.loadUrl(store.lastUrl(endpoint));
            return;
        }
        if (decision.showPairing) {
            if (decision.dropSavedToken) {
                credentials.remove(endpoint.id);
            }
            enrollment.beginEnrolledPairing(endpoint.id, returnId);
            showPairing(endpoint);
            pairingMessage.setText(decision.message);
            return;
        }
        showCantReach(endpoint, decision);
    }

    private void showPairing(Endpoint endpoint) {
        showingReachFailure = false;
        setPairingEntryVisible(true);
        pairingTitle.setText("Pair with " + endpoint.name);
        pairingHint.setText("On that computer run agent-bridge pair, then enter the 8-digit code. Cancel returns to the previous machine. HTTPS is never changed automatically.");
        pairingForgetButton.setText(enrollment.canForget() ? "Forget" : "Remove");
        pairingForgetButton.setVisibility(
                enrollment.canForget() || enrollment.canRemoveEnrolled() ? View.VISIBLE : View.GONE);
        pairingEditButton.setVisibility(View.VISIBLE);
        pairingOverlay.setVisibility(View.VISIBLE);
        pairingInFlight = false;
        setPairingControlsEnabled(true);
        progress.setVisibility(View.GONE);
        syncTopBar();
        if (statusById.get(endpoint.id) == null || "connecting".equals(statusById.get(endpoint.id))) {
            statusView.setText("Pairing required");
            statusView.setTextColor(COLOR_CONNECTING);
        }
    }

    private void showCantReach(Endpoint endpoint, SavedSignIn decision) {
        showingReachFailure = true;
        setPairingEntryVisible(false);
        pairingTitle.setText(SavedSignIn.title(endpoint.name, decision));
        pairingHint.setText("The saved sign-in was kept. This is not a request to pair.");
        pairingMessage.setText(decision.message);
        pairingForgetButton.setText("Retry");
        pairingForgetButton.setVisibility(View.VISIBLE);
        pairingEditButton.setVisibility(View.GONE);
        pairingOverlay.setVisibility(View.VISIBLE);
        pairingInFlight = false;
        setPairingControlsEnabled(true);
        progress.setVisibility(View.GONE);
        if (topBar != null) topBar.setVisibility(View.VISIBLE);
        setStatus(endpoint.id, reachStatus(decision));
    }

    private static String reachStatus(SavedSignIn decision) {
        if (decision.message.toLowerCase(java.util.Locale.ROOT).contains("certificate")) return "tls";
        return "unreachable";
    }

    private void setPairingEntryVisible(boolean visible) {
        int state = visible ? View.VISIBLE : View.GONE;
        if (pinInput != null) pinInput.setVisibility(state);
        if (pairButton != null) pairButton.setVisibility(state);
        if (tokenFallbackInput != null) tokenFallbackInput.setVisibility(state);
        if (tokenButton != null) tokenButton.setVisibility(state);
    }

    private void retrySavedSignIn() {
        Endpoint endpoint = endpointById(currentId);
        WebView webView = endpoint == null ? null : webViews.get(endpoint.id);
        if (endpoint == null || webView == null) return;
        authenticateThenLoad(endpoint, webView, previousWorkingId);
    }

    private void hidePairing() {
        showingReachFailure = false;
        pairingOverlay.setVisibility(View.GONE);
        pairingInFlight = false;
        setPairingControlsEnabled(true);
        syncTopBar();
    }

    private void setPairingControlsEnabled(boolean enabled) {
        pairButton.setEnabled(enabled);
        tokenButton.setEnabled(enabled);
        pairingCancelButton.setEnabled(true);
        pairingEditButton.setEnabled(true);
        pairingForgetButton.setEnabled(true);
    }

    private void cancelPairing() {
        if (appLockState.locked) {
            recoveryPairing = false;
            hidePairing();
            if (webContainer != null) webContainer.setVisibility(View.GONE);
            presentLock(null);
            return;
        }
        if (showingReachFailure) {
            String back = previousWorkingId;
            if (back != null && !back.equals(currentId) && endpointById(back) != null) {
                showingReachFailure = false;
                setPairingEntryVisible(true);
                hidePairing();
                selectEndpoint(back);
                refreshMachineList();
            }
            return;
        }
        EnrollmentSession.BackResult result = enrollment.cancel();
        hidePairing();
        if (result == EnrollmentSession.BackResult.RETURN_TO_MACHINE
                && enrollment.currentId() != null
                && !enrollment.currentId().equals(currentId)) {
            selectEndpoint(enrollment.currentId());
        }
        refreshMachineList();
    }

    private void editPairingAddress() {
        Endpoint target = enrollment.pairingTarget();
        if (target == null) target = endpointById(currentId);
        if (target == null) return;
        showEndpointDialog(target, enrollment.canForget());
    }

    private void forgetPairingMachine() {
        if (enrollment.canForget()) {
            cancelPairing();
            return;
        }
        if (enrollment.canRemoveEnrolled()) {
            confirmRemoveCurrent();
        }
    }

    private void applyPairingFailure(PairingResult result) {
        enrollment.fail(result);
        setPairingControlsEnabled(true);
        pairingInFlight = false;
        pairingMessage.setText(result.error);
        pairingEditButton.setVisibility(result.offerEditAddress ? View.VISIBLE : View.VISIBLE);
        if (result.kind == PairingResult.Kind.TLS) {
            statusView.setText("Certificate not trusted — edit address");
            statusView.setTextColor(COLOR_OFFLINE);
        } else if (result.kind == PairingResult.Kind.UNREACHABLE) {
            statusView.setText("Unreachable — edit address or cancel");
            statusView.setTextColor(COLOR_OFFLINE);
        } else if (result.kind == PairingResult.Kind.REJECTED_PIN) {
            statusView.setText("Pairing code rejected or expired");
            statusView.setTextColor(COLOR_OFFLINE);
        } else if (result.kind == PairingResult.Kind.REJECTED_CREDENTIAL) {
            statusView.setText("Saved sign-in was rejected");
            statusView.setTextColor(COLOR_OFFLINE);
        }
    }

    private Endpoint pairingEndpoint() {
        Endpoint target = enrollment.pairingTarget();
        return target != null ? target : endpointById(currentId);
    }

    private void submitPairingCode() {
        Endpoint endpoint = pairingEndpoint();
        if (endpoint == null || pairingInFlight) return;
        String code = pinInput.getText().toString().trim();
        if (code.length() != 8) {
            pinInput.setError("Enter the 8-digit pairing code.");
            return;
        }
        pairingInFlight = true;
        enrollment.markInFlight();
        setPairingControlsEnabled(false);
        pairingMessage.setText("Pairing…");
        probes.execute(() -> {
            PairingResult result = PairingClient.pair(endpoint.baseUrl, code, PairingClient.deviceName());
            mainHandler.post(() -> finishPairing(endpoint, webViews.get(endpoint.id), result, result.token));
        });
    }

    private void submitFallbackToken() {
        Endpoint endpoint = pairingEndpoint();
        if (endpoint == null || pairingInFlight) return;
        String token = tokenFallbackInput.getText().toString().trim();
        if (token.isEmpty()) {
            tokenFallbackInput.setError("Paste the access token once.");
            return;
        }
        pairingInFlight = true;
        enrollment.markInFlight();
        setPairingControlsEnabled(false);
        pairingMessage.setText("Saving sign-in…");
        probes.execute(() -> {
            PairingResult result = PairingClient.login(endpoint.baseUrl, token);
            mainHandler.post(() -> finishPairing(endpoint, webViews.get(endpoint.id), result, token));
        });
    }

    private void finishPairing(Endpoint endpoint, WebView webView, PairingResult result, String tokenToStore) {
        pairingInFlight = false;
        setPairingControlsEnabled(true);
        if (result.ok) {
            if (enrollment.canForget() && endpointById(endpoint.id) == null) {
                endpoints.add(endpoint);
                store.save(endpoints);
            }
            enrollment.succeed();
            enrollment.syncEnrolled(endpoints, endpoint.id);
            if (tokenToStore != null && !tokenToStore.isEmpty()) {
                credentials.put(endpoint.id, tokenToStore);
            }
            pinInput.setText("");
            tokenFallbackInput.setText("");
            hidePairing();
            AppLockGate.State nextLock = AppLockGate.observePairingSuccess(appLockState);
            if (appLockState.locked && !nextLock.cleared) {
                presentLock("Pairing finished, and the app lock is still on.");
                return;
            }
            if (nextLock.cleared) {
                adoptClear(nextLock);
                contentBooted = true;
            }
            selectEndpoint(endpoint.id, store.lastUrl(endpoint));
            WebView live = webViews.get(endpoint.id);
            if (live != null) {
                applySessionCookie(endpoint, live, result.cookie);
                live.loadUrl(store.lastUrl(endpoint));
            }
            if (nextLock.cleared) consumePending();
            return;
        }
        applyPairingFailure(result);
        if (!result.pairingSupported) {
            pairingMessage.setText(result.error + " Use the access token field once, or recycle this Yom Remote host onto the pairing build.");
        }
        if (result.kind == PairingResult.Kind.TLS) {
            setStatus(endpoint.id, "tls");
        } else if (result.rateLimited || result.kind == PairingResult.Kind.UNREACHABLE) {
            setStatus(endpoint.id, "offline");
        }
    }

    private void applySessionCookie(Endpoint endpoint, WebView webView, String cookieValue) {
        if (cookieValue == null || cookieValue.isEmpty()) return;
        CookieManager cookies = WebViewCompat.getProfile(webView).getCookieManager();
        StringBuilder cookie = new StringBuilder("ab_session=").append(cookieValue).append("; Path=/");
        if (endpoint.baseUrl.startsWith("https://")) {
            cookie.append("; Secure");
        }
        cookies.setCookie(endpoint.baseUrl, cookie.toString());
        cookies.flush();
    }

    @SuppressLint("RequiresFeature") // guarded below; lint does not model the retained activity feature gate
    private WebView createWebView(Endpoint endpoint) {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) {
            throw new IllegalStateException("Android System WebView does not support isolated profiles.");
        }
        WebView webView = new WebView(this);
        WebViewCompat.setProfile(webView, profileName(endpoint.id));

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        // File-input picks arrive as content:// URIs. Blocking content access
        // made Gallery/Files appear to do nothing after a successful chooser.
        settings.setAllowContentAccess(true);
        settings.setJavaScriptCanOpenWindowsAutomatically(true);
        settings.setSupportMultipleWindows(true);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setMediaPlaybackRequiresUserGesture(true);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        settings.setUserAgentString(settings.getUserAgentString() + " YomRemoteAndroid/0.3.24");
        settings.setSafeBrowsingEnabled(true);

        CookieManager cookies = WebViewCompat.getProfile(webView).getCookieManager();
        cookies.setAcceptCookie(true);
        cookies.setAcceptThirdPartyCookies(webView, false);

        webView.addJavascriptInterface(new YomrShell(), "YomrShell");
        webView.setBackgroundColor(COLOR_BG);
        webView.setWebViewClient(new MachineWebViewClient(endpoint.id));
        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(
                    WebView source,
                    ValueCallback<Uri[]> callback,
                    FileChooserParams params) {
                if (pendingFileChooser != null) {
                    pendingFileChooser.onReceiveValue(null);
                }
                pendingFileChooser = callback;
                boolean multiple = params != null
                        && params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE;
                try {
                    startActivityForResult(FileChooserSupport.chooserIntent(params), FILE_CHOOSER_REQUEST);
                    return true;
                } catch (ActivityNotFoundException first) {
                    try {
                        startActivityForResult(
                                FileChooserSupport.fallbackIntent(multiple), FILE_CHOOSER_REQUEST);
                        return true;
                    } catch (ActivityNotFoundException error) {
                        pendingFileChooser.onReceiveValue(null);
                        pendingFileChooser = null;
                        Toast.makeText(MainActivity.this, "No file picker is available.", Toast.LENGTH_SHORT).show();
                        return true;
                    }
                }
            }

            @Override
            public void onProgressChanged(WebView view, int newProgress) {
                if (endpoint.id.equals(currentId)) {
                    progress.setVisibility(newProgress < 100 ? View.VISIBLE : View.GONE);
                }
            }

            @Override
            public boolean onCreateWindow(
                    WebView view, boolean isDialog, boolean isUserGesture, Message resultMsg) {
                WebView.HitTestResult hit = view.getHitTestResult();
                String href = hit == null ? null : hit.getExtra();
                if (href != null && !href.isEmpty()) {
                    openInPlaceOrHandle(view, endpoint.id, href);
                    return false;
                }
                WebView probe = new WebView(view.getContext());
                probe.setWebViewClient(new WebViewClient() {
                    private boolean routeProbe(WebView source, String url) {
                        if (url == null || url.startsWith("about:") || url.startsWith("javascript:")) {
                            return true;
                        }
                        openInPlaceOrHandle(view, endpoint.id, url);
                        source.destroy();
                        return true;
                    }

                    @Override
                    public boolean shouldOverrideUrlLoading(WebView source, WebResourceRequest request) {
                        return routeProbe(source, request.getUrl().toString());
                    }

                    @Override
                    public boolean shouldOverrideUrlLoading(WebView source, String url) {
                        return routeProbe(source, url);
                    }

                    @Override
                    public boolean onRenderProcessGone(WebView source, RenderProcessGoneDetail detail) {
                        source.destroy();
                        return true;
                    }
                });
                WebView.WebViewTransport transport = (WebView.WebViewTransport) resultMsg.obj;
                transport.setWebView(probe);
                resultMsg.sendToTarget();
                return true;
            }
        });
        webView.setDownloadListener((url, userAgent, disposition, mimeType, length) -> openExternal(url));
        return webView;
    }

    private void reloadCurrent() {
        WebView webView = currentWebView();
        if (webView == null) {
            if (endpoints.isEmpty()) {
                showEndpointDialog(null);
            }
            return;
        }
        Endpoint endpoint = endpointById(currentId);
        if (endpoint == null) return;
        setStatus(currentId, "connecting");
        if (webView.getUrl() == null) {
            authenticateThenLoad(endpoint, webView, previousWorkingId);
        } else {
            webView.reload();
        }
        probeAll();
    }

    private void showMachineMenu(View anchor) {
        PopupMenu menu = new PopupMenu(this, anchor);
        for (int i = 0; i < endpoints.size(); i++) {
            Endpoint endpoint = endpoints.get(i);
            android.view.MenuItem item = menu.getMenu().add(1, i, i, endpoint.name);
            item.setCheckable(true);
            item.setChecked(endpoint.id.equals(currentId));
        }
        if (!endpoints.isEmpty()) {
            menu.getMenu().add(android.view.Menu.NONE, android.view.Menu.NONE, endpoints.size(), "").setEnabled(false);
        }
        menu.getMenu().add("Add machine");
        if (endpointById(currentId) != null) {
            boolean addon = EndpointStore.isYomg(endpointById(currentId));
            if (!addon) {
                menu.getMenu().add("Edit current machine");
                menu.getMenu().add("Pair current machine");
            }
            menu.getMenu().add("Clear current sign-in");
            menu.getMenu().add("Remove current machine");
            menu.getMenu().add("Open current in browser");
        }
        menu.getMenu().add("Navigation trace");
        menu.getMenu().add("App details");
        menu.setOnMenuItemClickListener(item -> {
            if (item.getGroupId() == 1) {
                int index = item.getItemId();
                if (index >= 0 && index < endpoints.size()) {
                    selectEndpoint(endpoints.get(index).id);
                }
                return true;
            }
            String title = item.getTitle().toString();
            if (title.equals("Add machine")) {
                showEndpointDialog(null);
            } else if (title.equals("Edit current machine")) {
                showEndpointDialog(endpointById(currentId));
            } else if (title.equals("Pair current machine")) {
                Endpoint endpoint = endpointById(currentId);
                if (endpoint != null) {
                    credentials.remove(endpoint.id);
                    WebView webView = currentWebView();
                    if (webView != null) webView.stopLoading();
                    showPairing(endpoint);
                }
            } else if (title.equals("Clear current sign-in")) {
                confirmClearCurrent();
            } else if (title.equals("Remove current machine")) {
                confirmRemoveCurrent();
            } else if (title.equals("Open current in browser")) {
                Endpoint endpoint = endpointById(currentId);
                if (endpoint != null) openExternal(endpoint.baseUrl);
            } else if (title.equals("Navigation trace")) {
                showNavigationTrace();
            } else if (title.equals("App details")) {
                Intent intent = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.parse("package:" + getPackageName()));
                startActivity(intent);
            }
            return true;
        });
        menu.show();
    }

    private void showEndpointDialog(Endpoint existing) {
        showEndpointDialog(existing, false);
    }

    private void showEndpointDialog(Endpoint existing, boolean pendingOnly) {
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setPadding(dp(24), dp(8), dp(24), 0);

        EditText nameInput = new EditText(this);
        nameInput.setHint("Machine name (for example, Workstation)");
        nameInput.setSingleLine(true);
        if (existing != null) nameInput.setText(existing.name);
        form.addView(nameInput, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        EditText urlInput = new EditText(this);
        urlInput.setHint("https://bridge.example.com");
        urlInput.setSingleLine(true);
        urlInput.setInputType(android.text.InputType.TYPE_CLASS_TEXT | android.text.InputType.TYPE_TEXT_VARIATION_URI);
        if (existing != null) urlInput.setText(existing.baseUrl);
        form.addView(urlInput, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle(existing == null ? "Add Yom Remote machine" : "Edit machine")
                .setView(form)
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Save", null)
                .create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(view -> {
            String name = nameInput.getText().toString().trim();
            if (name.isEmpty()) {
                nameInput.setError("Enter a machine name.");
                return;
            }
            final String normalized;
            try {
                normalized = EndpointUrls.normalize(urlInput.getText().toString());
            } catch (IllegalArgumentException error) {
                urlInput.setError(error.getMessage());
                return;
            }

            if (pendingOnly && existing != null) {
                Endpoint replacement = new Endpoint(existing.id, name, normalized);
                enrollment.replacePairingAddress(replacement);
                showPairing(replacement);
                dialog.dismiss();
                return;
            }
            if (existing == null) {
                Endpoint created = EndpointStore.create(name, normalized);
                endpoints.add(created);
                currentId = created.id;
            } else if (existing.baseUrl.equals(normalized)) {
                replaceEndpoint(existing.id, new Endpoint(existing.id, name, normalized));
                currentId = existing.id;
            } else {
                // A URL change gets a fresh profile so cookies from an old machine
                // can never cross into a replacement endpoint on the same host.
                int position = indexOf(existing.id);
                disposeEndpoint(existing.id, true);
                Endpoint replacement = EndpointStore.create(name, normalized);
                endpoints.set(position, replacement);
                currentId = replacement.id;
            }
            store.save(endpoints);
            enrollment.syncEnrolled(endpoints, currentId);
            refreshMachineList();
            selectEndpoint(currentId);
            probeAll();
            dialog.dismiss();
        }));
        dialog.show();
    }

    private void confirmClearCurrent() {
        Endpoint endpoint = endpointById(currentId);
        if (endpoint == null) return;
        new AlertDialog.Builder(this)
                .setTitle("Clear " + endpoint.name + " sign-in?")
                .setMessage("Only this machine profile's cookies, cache, stored pairing credential, and local web data are removed.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Clear", (dialog, which) -> {
                    int position = indexOf(endpoint.id);
                    credentials.remove(endpoint.id);
                    disposeEndpoint(endpoint.id, true);
                    Endpoint signedOut = EndpointStore.create(endpoint.name, endpoint.baseUrl);
                    endpoints.set(position, signedOut);
                    currentId = signedOut.id;
                    store.save(endpoints);
                    refreshMachineList();
                    selectEndpoint(currentId);
                })
                .show();
    }

    private void confirmRemoveCurrent() {
        Endpoint endpoint = endpointById(currentId);
        if (endpoint == null) return;
        new AlertDialog.Builder(this)
                .setTitle("Remove " + endpoint.name + "?")
                .setMessage("The endpoint and only its isolated app sign-in data will be removed. Server conversations are untouched.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Remove", (dialog, which) -> {
                    int oldIndex = indexOf(endpoint.id);
                    credentials.remove(endpoint.id);
                    disposeEndpoint(endpoint.id, true);
                    endpoints.remove(oldIndex);
                    currentId = endpoints.isEmpty() ? null : endpoints.get(Math.min(oldIndex, endpoints.size() - 1)).id;
                    store.save(endpoints);
                    if (currentId != null) store.setSelectedId(currentId);
                    enrollment.syncEnrolled(endpoints, currentId);
                    hidePairing();
                    refreshMachineList();
                    if (currentId == null) {
                        showEmptyState();
                    } else {
                        selectEndpoint(currentId);
                    }
                })
                .show();
    }

    private void disposeEndpoint(String endpointId, boolean deleteProfile) {
        WebView webView = webViews.remove(endpointId);
        if (webView != null) {
            if (webView.getParent() instanceof ViewGroup) {
                ((ViewGroup) webView.getParent()).removeView(webView);
            }
            webView.stopLoading();
            webView.destroy();
        }
        store.removeLastUrl(endpointId);
        statusById.remove(endpointId);
        if (deleteProfile && WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) {
            try {
                ProfileStore.getInstance().deleteProfile(profileName(endpointId));
            } catch (RuntimeException ignored) {
                // WebView may finish asynchronous profile cleanup after destroy.
            }
        }
    }

    private void showEmptyState() {
        hidePairing();
        webContainer.removeAllViews();
        TextView empty = new TextView(this);
        empty.setText("No Yom Remote machines configured.\n\nTap Machines → Add machine.");
        empty.setTextColor(COLOR_MUTED);
        empty.setTextSize(17);
        empty.setGravity(Gravity.CENTER);
        empty.setPadding(dp(32), dp(32), dp(32), dp(32));
        webContainer.addView(empty, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        progress.setVisibility(View.GONE);
        statusView.setText("No machine selected");
        statusView.setTextColor(COLOR_MUTED);
    }

    private void showUnsupportedWebView() {
        webContainer.removeAllViews();
        TextView warning = new TextView(this);
        warning.setText("Yom Remote needs a current Android System WebView to isolate each machine's sign-in. Update Android System WebView, then reopen the app.");
        warning.setTextColor(COLOR_TEXT);
        warning.setTextSize(17);
        warning.setGravity(Gravity.CENTER);
        warning.setPadding(dp(32), dp(32), dp(32), dp(32));
        webContainer.addView(warning, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        progress.setVisibility(View.GONE);
        statusView.setText("WebView update required");
        statusView.setTextColor(COLOR_OFFLINE);
    }

    private void probeAll() {
        for (Endpoint endpoint : new ArrayList<>(endpoints)) {
            probes.execute(() -> {
                boolean online = false;
                HttpURLConnection connection = null;
                try {
                    connection = (HttpURLConnection) new URL(EndpointUrls.healthUrl(endpoint.baseUrl)).openConnection();
                    connection.setConnectTimeout(4000);
                    connection.setReadTimeout(4000);
                    connection.setInstanceFollowRedirects(false);
                    connection.setRequestProperty("Connection", "close");
                    int code = connection.getResponseCode();
                    online = code >= 200 && code < 400;
                } catch (javax.net.ssl.SSLException ignored) {
                    mainHandler.post(() -> {
                        if (endpointById(endpoint.id) != null) setStatus(endpoint.id, "tls");
                    });
                    return;
                } catch (Exception ignored) {
                    online = false;
                } finally {
                    if (connection != null) connection.disconnect();
                }
                boolean result = online;
                mainHandler.post(() -> {
                    if (endpointById(endpoint.id) != null) {
                        setStatus(endpoint.id, result ? "online" : "offline");
                    }
                });
            });
        }
    }

    private void setStatus(String endpointId, String status) {
        statusById.put(endpointId, status);
        machineAdapter.notifyDataSetChanged();
        if (endpointId != null && endpointId.equals(currentId)) {
            showCurrentStatus();
            tintMachineIcon();
        }
    }

    private void showCurrentStatus() {
        String status = statusById.getOrDefault(currentId, "connecting");
        tintMachineIcon();
        if (status.equals("online")) {
            statusView.setText("● Online");
            statusView.setTextColor(COLOR_ONLINE);
            progress.setVisibility(View.GONE);
        } else if (status.equals("offline")) {
            statusView.setText("● Offline — tap to retry");
            statusView.setTextColor(COLOR_OFFLINE);
            progress.setVisibility(View.GONE);
        } else if (status.equals("tls")) {
            statusView.setText("● Certificate not trusted — tap to retry");
            statusView.setTextColor(COLOR_OFFLINE);
            progress.setVisibility(View.GONE);
        } else if (status.equals("unreachable")) {
            Endpoint endpoint = endpointById(currentId);
            String name = endpoint == null ? "this machine" : endpoint.name;
            statusView.setText("Can't reach " + name);
            statusView.setTextColor(COLOR_OFFLINE);
            progress.setVisibility(View.GONE);
        } else {
            statusView.setText("Connecting…");
            statusView.setTextColor(COLOR_CONNECTING);
            progress.setVisibility(View.VISIBLE);
        }
    }

    private void openExternal(String url) {
        if (url == null || url.isEmpty()) return;
        // Access and YOMG decisions come back as STAY or SWITCH, so this
        // cannot hand them to an Intent. A STAY result loads here.
        if (!handleNavigation(currentId, url)) {
            WebView webView = currentWebView();
            if (webView != null) webView.loadUrl(url);
        }
    }

    private void launchViewIntent(String url) {
        if (url == null || url.isEmpty()) return;
        if (NavigationPolicy.forbidsIntent(url)) {
            WebView webView = currentWebView();
            if (webView != null && EndpointStore.isYomg(endpointById(currentId))) {
                webView.loadUrl(url);
                return;
            }
            if (endpointById(EndpointStore.YOMG_ID) == null) {
                EndpointStore.ensureYomgRow(endpoints);
                store.save(endpoints);
                enrollment.syncEnrolled(endpoints, currentId);
            }
            selectEndpoint(EndpointStore.YOMG_ID, url);
            return;
        }
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
        } catch (ActivityNotFoundException error) {
            Toast.makeText(this, "No app can open this link.", Toast.LENGTH_SHORT).show();
        }
    }

    private void showNavigationTrace() {
        TextView text = new TextView(this);
        text.setText(navigationTrace.render());
        text.setTextIsSelectable(true);
        text.setTextColor(COLOR_TEXT);
        text.setTextSize(12);
        text.setPadding(dp(16), dp(12), dp(16), dp(12));
        ScrollView scroll = new ScrollView(this);
        scroll.addView(text);
        new AlertDialog.Builder(this)
                .setTitle("Navigation trace")
                .setView(scroll)
                .setPositiveButton("Close", null)
                .show();
    }

    private final AccessBrowserSignIn.Host accessHost = new AccessBrowserSignIn.Host() {
        @Override
        public void showMessage(String text) {
            Toast.makeText(MainActivity.this, text, Toast.LENGTH_LONG).show();
        }

        @Override
        public void loadInYomg(String url) {
            MainActivity.this.loadInYomg(url);
        }

        @Override
        public void setAccessCookie(String cookieHeader) {
            MainActivity.this.setAccessCookie(cookieHeader);
        }

        @Override
        public boolean stillOnYomg() {
            return EndpointStore.isYomg(endpointById(currentId));
        }
    };

    /** Chrome finished Access, or Chrome could not open and the page stays in the app. */
    private void loadInYomg(String url) {
        if (url == null || url.isEmpty()) return;
        yomgSignIn.observe(EndpointStore.YOMG_ID, url, endpoints);
        if (endpointById(EndpointStore.YOMG_ID) == null) {
            EndpointStore.ensureYomgRow(endpoints);
            store.save(endpoints);
            enrollment.syncEnrolled(endpoints, currentId);
        }
        hidePairing();
        if (!EndpointStore.YOMG_ID.equals(currentId)) {
            selectEndpoint(EndpointStore.YOMG_ID, url);
            return;
        }
        WebView webView = webViews.get(EndpointStore.YOMG_ID);
        if (webView != null) webView.loadUrl(url);
    }

    @SuppressLint("RequiresFeature") // YOMG WebViews are created only after the profile gate
    private void setAccessCookie(String cookieHeader) {
        if (cookieHeader == null || cookieHeader.isEmpty()) return;
        Endpoint endpoint = endpointById(EndpointStore.YOMG_ID);
        if (endpoint == null) return;
        WebView webView = webViews.get(endpoint.id);
        if (webView == null) {
            webView = createWebView(endpoint);
            webViews.put(endpoint.id, webView);
        }
        try {
            CookieManager cookies = WebViewCompat.getProfile(webView).getCookieManager();
            cookies.setAcceptCookie(true);
            cookies.setCookie(EndpointStore.YOMG_URL, cookieHeader);
            cookies.flush();
        } catch (RuntimeException ignored) {
            // A rejected cookie leaves YOMG on its own sign-in page.
        }
    }

    private void flushCookies(WebView webView) {
        if (webView == null) return;
        try {
            WebViewCompat.getProfile(webView).getCookieManager().flush();
        } catch (RuntimeException ignored) {
        }
    }

    private String validSelectedId(String candidate) {
        if (candidate != null && endpointById(candidate) != null) return candidate;
        return endpoints.isEmpty() ? null : endpoints.get(0).id;
    }

    private Endpoint endpointById(String endpointId) {
        if (endpointId == null) return null;
        for (Endpoint endpoint : endpoints) {
            if (endpoint.id.equals(endpointId)) return endpoint;
        }
        return null;
    }

    private int indexOf(String endpointId) {
        if (endpointId == null) return -1;
        for (int index = 0; index < endpoints.size(); index++) {
            if (endpoints.get(index).id.equals(endpointId)) return index;
        }
        return -1;
    }

    private void replaceEndpoint(String id, Endpoint replacement) {
        int index = indexOf(id);
        if (index >= 0) endpoints.set(index, replacement);
    }

    private WebView currentWebView() {
        return currentId == null ? null : webViews.get(currentId);
    }

    private static String profileName(String endpointId) {
        return EndpointStore.profileName(endpointId);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == FILE_CHOOSER_REQUEST && pendingFileChooser != null) {
            Uri[] result = FileChooserSupport.parseResult(resultCode, data);
            pendingFileChooser.onReceiveValue(result);
            pendingFileChooser = null;
        }
    }

    public final class YomrShell {
        @JavascriptInterface
        public String listMachines() {
            JSONArray rows = new JSONArray();
            for (Endpoint endpoint : endpoints) {
                try {
                    JSONObject row = new JSONObject();
                    row.put("id", endpoint.id);
                    row.put("name", endpoint.name);
                    row.put("url", endpoint.baseUrl);
                    row.put("current", endpoint.id.equals(currentId));
                    row.put("status", statusById.getOrDefault(endpoint.id, "connecting"));
                    rows.put(row);
                } catch (org.json.JSONException ignored) {
                }
            }
            return rows.toString();
        }

        @JavascriptInterface
        public void switchMachine(String endpointId) {
            mainHandler.post(() -> selectEndpoint(endpointId));
        }

        @JavascriptInterface
        public void openExternal(String url) {
            if (url == null) return;
            String trimmed = url.trim();
            if (!trimmed.startsWith("http://") && !trimmed.startsWith("https://")) return;
            mainHandler.post(() -> MainActivity.this.openExternal(trimmed));
        }
    }

    @Override
    public void onBackPressed() {
        super.onBackPressed();
    }

    private boolean handleBack() {
        if (appLockChrome != null && appLockChrome.settingsVisible()) {
            hideAppLockSettings();
            return true;
        }
        if (appLockState.locked) {
            if (pairingOverlay != null && pairingOverlay.getVisibility() == View.VISIBLE) {
                cancelPairing();
                return true;
            }
            if (recoveryShowingYomg || recoveryBrowserVisible) {
                stopYomgRecovery();
                return true;
            }
            return true;
        }
        if (pairingOverlay.getVisibility() == View.VISIBLE) {
            cancelPairing();
            return true;
        }
        WebView webView = currentWebView();
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
            return true;
        }
        return returnFromYomg();
    }

    /** Back at the start of YOMG returns to the previous machine. Machine pages are unchanged. */
    private boolean returnFromYomg() {
        if (!EndpointStore.isYomg(endpointById(currentId))) return false;
        if (previousWorkingId == null || previousWorkingId.equals(currentId)) return false;
        if (endpointById(previousWorkingId) == null) return false;
        selectEndpoint(previousWorkingId);
        return true;
    }

    @Override
    protected void onPause() {
        applySecureFlag(true);
        for (WebView webView : webViews.values()) {
            flushCookies(webView);
        }
        WebView webView = currentWebView();
        if (webView != null) webView.onPause();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        applySecureFlag();
        if (!appLockState.locked) {
            WebView webView = currentWebView();
            if (webView != null) webView.onResume();
            if (contentBooted && !endpoints.isEmpty()) probeAll();
        }
        if (shellReady && notificationsAllowed()) {
            TurnNotifyService.start(this);
        }
    }

    @Override
    protected void onDestroy() {
        for (WebView webView : webViews.values()) {
            webView.stopLoading();
            webView.destroy();
        }
        webViews.clear();
        accessBrowser.cancel();
        probes.shutdownNow();
        super.onDestroy();
    }

    private String idBeforeRecovery;

    private void loadAppLock() {
        appLockStore = new AppLockStore(this);
        AppLockStore.Loaded loaded = appLockStore.load();
        if (loaded.unreadable) {
            appLockConfig = AppLockGate.Config.off();
            appLockSecret = null;
            appLockState = AppLockGate.unreadableColdStart();
        } else {
            appLockConfig = loaded.config;
            appLockSecret = loaded.secret;
            appLockState = AppLockGate.coldStart(loaded.config, loaded.failures, loaded.lockedUntilMs);
        }
        lockReady = true;
    }

    private void bootContent() {
        if (contentBooted || appLockState.locked) return;
        contentBooted = true;
        if (!multiProfileSupported) {
            showUnsupportedWebView();
            return;
        }
        if (endpoints.isEmpty()) {
            showEmptyState();
            showEndpointDialog(null);
        } else {
            selectEndpoint(currentId);
            probeAll();
        }
    }

    private void showShellMenu(View anchor) {
        if (appLockState.locked) return;
        PopupMenu menu = new PopupMenu(this, anchor);
        boolean yomg = EndpointStore.isYomg(endpointById(currentId));
        menu.getMenu().add(0, 1, 0, yomg ? "Navigation trace" : "Page settings");
        menu.getMenu().add(0, 2, 1, "App lock");
        menu.setOnMenuItemClickListener(item -> {
            if (item.getItemId() == 2) {
                showAppLockSettings();
                return true;
            }
            if (yomg) showNavigationTrace();
            else openWebSettingsOrChatMenu();
            return true;
        });
        menu.show();
    }

    private void syncLockForForeground() {
        if (!lockReady || appLockChrome == null) return;
        AppLockGate.State next = AppLockGate.onForeground(
                appLockState, appLockConfig, System.currentTimeMillis());
        boolean becameLocked = next.locked && !appLockState.locked;
        appLockState = next;
        if (!appLockState.locked) return;
        if (becameLocked) {
            biometricOffered = false;
            clearRecoveryFlags();
            hidePairing();
            presentLock(null);
        }
        maybeOfferBiometric();
    }

    private void presentLock(String message) {
        if (appLockChrome == null) return;
        appLockChrome.hideSettings();
        layoutLockCover(recoveryBrowserVisible);
        if (webContainer != null && !recoveryBrowserVisible) {
            webContainer.setVisibility(recoveryShowingYomg ? View.INVISIBLE : View.GONE);
        }
        if (topBar != null && !recoveryBrowserVisible) {
            topBar.setVisibility(View.GONE);
        }
        applySecureFlag();
        boolean enrolled = AppLockBiometric.enrolled(this);
        appLockChrome.render(appLockState, appLockConfig, enrolled, message);
        WebView visibleRecovery = recoveryShowingYomg ? currentWebView() : null;
        for (WebView webView : webViews.values()) {
            if (webView == visibleRecovery) webView.onResume();
            else webView.onPause();
        }
        // TurnNotifyService keeps running. A tap opens this cover, then the chat.
    }

    private void layoutLockCover(boolean banner) {
        View cover = appLockChrome.lockView();
        FrameLayout.LayoutParams params = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                banner ? ViewGroup.LayoutParams.WRAP_CONTENT : ViewGroup.LayoutParams.MATCH_PARENT);
        params.gravity = Gravity.TOP;
        cover.setLayoutParams(params);
    }

    private void showAppLockSettings() {
        if (appLockState.locked || appLockChrome == null) return;
        appLockChrome.showSettings(appLockConfig, appLockSecret != null, AppLockBiometric.enrolled(this));
        applySecureFlag();
    }

    private void hideAppLockSettings() {
        if (appLockChrome != null) appLockChrome.hideSettings();
        applySecureFlag();
    }

    /**
     * FLAG_SECURE stays on whenever the lock is armed, including while the
     * app is unlocked. Screenshots and Recents thumbnails are blocked for
     * that whole time. Apply this before super.onPause() so Recents never
     * captures chat.
     */
    private void applySecureFlag() {
        applySecureFlag(false);
    }

    private void applySecureFlag(boolean inBackground) {
        boolean settings = appLockChrome != null && appLockChrome.settingsVisible();
        boolean hold = AppLockSecureFlag.required(
                appLockConfig, settings, inBackground, appLockState != null && appLockState.locked);
        if (hold) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_SECURE);
        }
    }

    private void saveAppLock(
            boolean enabled,
            boolean biometric,
            AppLockGate.Timeout timeout,
            String newPin,
            boolean replacePin) {
        if (appLockState.locked) return;
        if (replacePin && newPin != null && !PinHasher.validPin(newPin)) {
            appLockChrome.settingsError("Use 4 to 8 digits.");
            return;
        }
        boolean useBiometric = biometric && AppLockBiometric.enrolled(this);
        String pinToHash = replacePin ? newPin : null;
        PinHasher.Secret previous = appLockSecret;
        probes.execute(() -> {
            PinHasher.Secret secret = previous;
            if (replacePin) {
                secret = pinToHash == null
                        ? null
                        : PinHasher.hash(pinToHash, PinHasher.DEFAULT_ITERATIONS, null);
            }
            PinHasher.Secret nextSecret = secret;
            AppLockGate.Config config = new AppLockGate.Config(
                    enabled, useBiometric, timeout, nextSecret != null);
            String rejection = AppLockGate.rejection(config);
            mainHandler.post(() -> {
                if (isFinishing()) return;
                if (rejection != null) {
                    appLockChrome.settingsError(rejection);
                    return;
                }
                appLockConfig = config;
                appLockSecret = nextSecret;
                appLockState = AppLockGate.unlock(appLockState);
                appLockStore.save(config, nextSecret, 0, 0L);
                hideAppLockSettings();
            });
        });
    }

    private void submitAppLockPin(String pin) {
        if (pinVerifyInFlight || appLockState == null || !appLockState.locked) return;
        long now = System.currentTimeMillis();
        long wait = PinBackoff.remaining(appLockState.pinLockedUntilMs, now);
        if (wait > 0L) {
            presentLock(pinWaitMessage(wait));
            return;
        }
        if (appLockState.unreadable) return;
        pinVerifyInFlight = true;
        if (appLockChrome != null) {
            appLockChrome.setUnlockBusy(true);
            appLockChrome.setMessage("Checking PIN…");
        }
        PinHasher.Secret secret = appLockSecret;
        probes.execute(() -> {
            boolean ok = PinHasher.verify(pin, secret);
            mainHandler.post(() -> finishAppLockPin(ok));
        });
    }

    private void finishAppLockPin(boolean verified) {
        pinVerifyInFlight = false;
        if (isFinishing() || isDestroyed()) return;
        if (appLockChrome != null) appLockChrome.setUnlockBusy(false);
        if (!appLockState.locked) return;
        AppLockGate.Attempt attempt = AppLockGate.applyPinResult(
                appLockState, verified, System.currentTimeMillis());
        appLockState = attempt.state;
        if (!attempt.accepted) {
            appLockStore.save(
                    appLockConfig, appLockSecret, appLockState.pinFailures, appLockState.pinLockedUntilMs);
            presentLock(attempt.waitMs > 0L ? pinWaitMessage(attempt.waitMs) : "Wrong PIN");
            return;
        }
        appLockStore.save(appLockConfig, appLockSecret, 0, 0L);
        revealApp();
    }

    private static String pinWaitMessage(long waitMs) {
        return "Try again in " + Math.max(1L, (waitMs + 999L) / 1000L) + " s";
    }

    private void beginForgotPin() {
        boolean enrolled = AppLockBiometric.enrolled(this);
        appLockState = AppLockGate.forgotPin(appLockState, enrolled);
        if (enrolled) {
            promptBiometric();
            return;
        }
        presentLock(null);
    }

    private void maybeOfferBiometric() {
        if (!appLockState.locked || biometricOffered || promptInFlight) return;
        if (appLockState.recovery == AppLockGate.Recovery.AWAITING_SIGN_IN) return;
        boolean want = appLockState.unreadable
                || appLockConfig.biometric
                || appLockState.recovery == AppLockGate.Recovery.BIOMETRIC;
        if (!want || !AppLockBiometric.enrolled(this)) return;
        promptBiometric();
    }

    private void promptBiometric() {
        if (promptInFlight) return;
        if (!AppLockBiometric.enrolled(this)) {
            appLockState = AppLockGate.forgotPin(appLockState, false);
            presentLock(null);
            return;
        }
        promptInFlight = true;
        biometricOffered = true;
        AppLockBiometric.prompt(this, new AppLockBiometric.Callback() {
            @Override
            public void onSucceeded() {
                onBiometricSucceeded();
            }

            @Override
            public void onFailedOrCanceled() {
                promptInFlight = false;
            }
        });
    }

    private void onBiometricSucceeded() {
        promptInFlight = false;
        if (appLockState.unreadable) {
            adoptClear(AppLockGate.clear(appLockState));
            revealApp();
            return;
        }
        appLockState = AppLockGate.unlock(appLockState);
        appLockStore.save(appLockConfig, appLockSecret, 0, 0L);
        revealApp();
    }

    private void revealApp() {
        biometricOffered = false;
        promptInFlight = false;
        clearRecoveryFlags();
        idBeforeRecovery = null;
        applySecureFlag();
        if (appLockChrome != null) appLockChrome.hideLock();
        if (webContainer != null) webContainer.setVisibility(View.VISIBLE);
        boolean pending = appLockState.pendingMachine != null;
        if (!contentBooted) {
            contentBooted = true;
            if (!multiProfileSupported) {
                showUnsupportedWebView();
                appLockState = AppLockGate.dropPending(appLockState);
                syncTopBar();
                return;
            }
            if (!pending) {
                if (endpoints.isEmpty()) {
                    showEmptyState();
                    showEndpointDialog(null);
                } else {
                    selectEndpoint(currentId);
                    probeAll();
                }
            } else if (!endpoints.isEmpty()) {
                probeAll();
            }
        }
        if (pending) consumePending();
        syncTopBar();
        WebView webView = currentWebView();
        if (webView != null) webView.onResume();
    }

    private void consumePending() {
        String machine = appLockState.pendingMachine;
        String path = appLockState.pendingPath;
        appLockState = AppLockGate.dropPending(appLockState);
        if (machine == null || path == null) return;
        Endpoint endpoint = NotifySession.matchMachine(machine, endpoints);
        if (endpoint == null) return;
        String url = NotifySession.openUrl(endpoint.baseUrl, path);
        if (url == null) return;
        selectEndpoint(endpoint.id, url);
    }

    private void adoptClear(AppLockGate.State next) {
        appLockConfig = AppLockGate.Config.off();
        appLockSecret = null;
        appLockState = next;
        if (appLockStore != null) appLockStore.clear();
        biometricOffered = false;
        promptInFlight = false;
        clearRecoveryFlags();
        idBeforeRecovery = null;
        if (appLockChrome != null) {
            appLockChrome.hideLock();
            appLockChrome.hideSettings();
        }
        applySecureFlag();
        if (webContainer != null) webContainer.setVisibility(View.VISIBLE);
        syncTopBar();
    }

    private void clearRecoveryFlags() {
        recoveryShowingYomg = false;
        recoveryBrowserVisible = false;
        recoveryPairing = false;
    }

    private void beginYomgRecovery() {
        if (appLockState.recovery != AppLockGate.Recovery.AWAITING_SIGN_IN) {
            appLockState = AppLockGate.forgotPin(appLockState, false);
        }
        if (!multiProfileSupported) {
            presentLock("This phone's WebView can't open YOMG. Pair a bridge instead.");
            return;
        }
        if (idBeforeRecovery == null) idBeforeRecovery = currentId;
        recoveryShowingYomg = true;
        recoveryBrowserVisible = false;
        recoveryPairing = false;
        if (webContainer != null) webContainer.setVisibility(View.INVISIBLE);
        selectEndpoint(EndpointStore.YOMG_ID);
        if (webContainer != null) webContainer.setVisibility(View.INVISIBLE);
        presentLock(null);
        WebView view = currentWebView();
        if (view != null && view.getUrl() != null) noteLockNavigation(view.getUrl());
    }

    private void beginPairRecovery() {
        if (appLockState.recovery != AppLockGate.Recovery.AWAITING_SIGN_IN) {
            appLockState = AppLockGate.forgotPin(appLockState, false);
        }
        recoveryShowingYomg = false;
        recoveryBrowserVisible = false;
        recoveryPairing = true;
        Endpoint endpoint = endpointById(currentId);
        if (endpoint == null || EndpointStore.isYomg(endpoint)) endpoint = firstBridge();
        if (endpoint == null) {
            presentLock("Add a bridge first, then pair it to remove the app lock.");
            return;
        }
        if (appLockChrome != null) appLockChrome.hideLock();
        if (webContainer != null) webContainer.setVisibility(View.GONE);
        showPairing(endpoint);
    }

    private Endpoint firstBridge() {
        for (Endpoint endpoint : endpoints) {
            if (endpoint != null && !EndpointStore.isYomg(endpoint)) return endpoint;
        }
        return null;
    }

    private void stopYomgRecovery() {
        recoveryShowingYomg = false;
        recoveryBrowserVisible = false;
        String restore = idBeforeRecovery;
        idBeforeRecovery = null;
        WebView view = currentWebView();
        if (view != null) {
            view.stopLoading();
            view.onPause();
        }
        if (!contentBooted && restore != null) {
            currentId = restore;
            store.setSelectedId(restore);
            if (webContainer != null) {
                webContainer.removeAllViews();
                webContainer.setVisibility(View.GONE);
            }
        } else if (restore != null && endpointById(restore) != null && !restore.equals(currentId)) {
            if (webContainer != null) webContainer.setVisibility(View.INVISIBLE);
            selectEndpoint(restore);
            if (webContainer != null) webContainer.setVisibility(View.GONE);
            WebView restored = currentWebView();
            if (restored != null) restored.onPause();
        } else if (webContainer != null) {
            webContainer.setVisibility(View.GONE);
        }
        appLockState = appLockState.copy(
                true,
                appLockState.backgroundAtMs,
                appLockState.pinFailures,
                appLockState.pinLockedUntilMs,
                appLockState.pendingMachine,
                appLockState.pendingPath,
                AppLockGate.Recovery.NONE,
                false,
                appLockState.unreadable,
                false);
        presentLock(null);
    }

    private void noteLockNavigation(String url) {
        if (handlingLockNavigation) return;
        if (!appLockState.locked || !recoveryShowingYomg) return;
        if (appLockState.recovery != AppLockGate.Recovery.AWAITING_SIGN_IN) return;
        handlingLockNavigation = true;
        try {
            boolean access = NavigationPolicy.isAccessUrl(url) || NavigationPolicy.isYomgAccessPath(url);
            boolean app = NavigationPolicy.isYomgAppPage(url);
            AppLockGate.State next = AppLockGate.observeRecoveryNavigation(appLockState, access, app);
            if (next.cleared) {
                adoptClear(next);
                contentBooted = true;
                consumePending();
                WebView view = currentWebView();
                if (view != null) view.onResume();
                return;
            }
            appLockState = next;
            if (access) {
                recoveryBrowserVisible = true;
                if (webContainer != null) webContainer.setVisibility(View.VISIBLE);
                WebView view = currentWebView();
                if (view != null) view.onResume();
                if (topBar != null) topBar.setVisibility(View.GONE);
                presentLock(null);
                return;
            }
            if (app && !next.sawAccess) {
                recoveryBrowserVisible = false;
                WebView view = currentWebView();
                if (view != null) {
                    view.stopLoading();
                    view.onPause();
                }
                if (webContainer != null) webContainer.setVisibility(View.GONE);
                presentLock("That page is already signed in, so it does not remove the app lock. Pair a bridge with a new code, or complete the access sign-in page.");
            }
        } finally {
            handlingLockNavigation = false;
        }
    }

    private final class MachineWebViewClient extends WebViewClient {
        private final String endpointId;

        private MachineWebViewClient(String endpointId) {
            this.endpointId = endpointId;
        }

        @Override
        public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
            noteLockNavigation(url);
            setStatus(endpointId, "connecting");
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            flushCookies(view);
            Endpoint endpoint = endpointById(endpointId);
            if (endpoint != null && EndpointUrls.sameOrigin(url, endpoint.baseUrl)) {
                store.setLastUrl(endpoint, url);
                setStatus(endpointId, "online");
                view.evaluateJavascript(ANDROID_SHELL_JS, null);
                view.evaluateJavascript(FileChooserSupport.attachPickerJs(), null);
                if (!EndpointStore.isYomg(endpoint)) {
                    view.evaluateJavascript(DevAuth.toolbarFixJs(), null);
                }
                String machinesJson = new YomrShell().listMachines();
                view.evaluateJavascript(
                        "(function(d){window.__yomrMachines=d;"
                                + "if(typeof fillApkMachines==='function')fillApkMachines();"
                                + "if(typeof wrapChatLinks==='function')wrapChatLinks();"
                                + "})(" + machinesJson + ");",
                        null);
                updateChrome(url);
                if (EndpointUrls.isChatPath(url)) readSurfaceTitle(view);
            }
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            if (!request.isForMainFrame()) return false;
            return handleNavigation(endpointId, request.getUrl().toString());
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, String url) {
            return handleNavigation(endpointId, url);
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (request.isForMainFrame()) setStatus(endpointId, "offline");
        }

        @Override
        public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse response) {
            if (request.isForMainFrame() && response.getStatusCode() >= 500) {
                setStatus(endpointId, "offline");
            }
        }

        @Override
        public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
            handler.cancel();
            setStatus(endpointId, "tls");
            Endpoint endpoint = endpointById(endpointId);
            if (endpoint != null && !EndpointStore.isYomg(endpoint) && endpointId.equals(currentId)) {
                showCantReach(endpoint, SavedSignIn.afterLogin(
                        endpoint.name,
                        PairingResult.fromThrowable(
                                new javax.net.ssl.SSLHandshakeException("certificate not trusted"))));
            }
        }

        @Override
        public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
            disposeEndpoint(endpointId, false);
            setStatus(endpointId, "offline");
            if (endpointId.equals(currentId)) {
                selectEndpoint(endpointId);
            }
            return true;
        }
    }

    /** target=_blank and window.open: STAY loads in this WebView, never a new app. */
    private void openInPlaceOrHandle(WebView view, String endpointId, String url) {
        if (!handleNavigation(endpointId, url)) {
            NavigationPolicy.Decision decision = NavigationPolicy.decide(
                    url, endpointId, endpoints, yomgSignIn.isActive());
            if (NavigationPolicy.loadsInCurrentWebView(decision) && view != null) {
                view.loadUrl(decision.url == null ? url : decision.url);
            }
        }
    }

    private boolean handleNavigation(String endpointId, String url) {
        NavigationPolicy.Decision decision = NavigationPolicy.decide(
                url, endpointId, endpoints, yomgSignIn.isActive());
        yomgSignIn.observe(endpointId, url, endpoints);
        navigationTrace.record(url, decision.kind);
        if (decision.kind == NavigationPolicy.Kind.STAY
                && AccessTransfer.isAccessLoginPage(url)
                && EndpointStore.isYomg(endpointById(endpointId))
                && accessBrowser.handOff(this, url, accessHost)) {
            return true;
        }
        switch (decision.kind) {
            case STAY:
            case IGNORE:
                return false;
            case SWITCH:
                if (endpointById(decision.endpointId) == null
                        && EndpointStore.YOMG_ID.equals(decision.endpointId)) {
                    EndpointStore.ensureYomgRow(endpoints);
                    store.save(endpoints);
                    enrollment.syncEnrolled(endpoints, currentId);
                }
                selectEndpoint(decision.endpointId, decision.url);
                return true;
            case ENROLL:
                enrollFromNavigation(decision);
                return true;
            case EXTERNAL:
            default:
                launchViewIntent(url);
                return true;
        }
    }

    private final class MachineAdapter extends ArrayAdapter<Endpoint> {
        MachineAdapter() {
            super(MainActivity.this, android.R.layout.simple_spinner_item, endpoints);
            setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        }

        @Override
        public View getView(int position, View convertView, ViewGroup parent) {
            TextView view = machineRow(position, convertView);
            view.setTextColor(COLOR_TEXT);
            view.setTextSize(15);
            view.setPadding(dp(4), 0, dp(4), 0);
            return view;
        }

        @Override
        public View getDropDownView(int position, View convertView, ViewGroup parent) {
            TextView view = machineRow(position, convertView);
            view.setTextColor(COLOR_TEXT);
            view.setTextSize(16);
            view.setPadding(dp(18), dp(14), dp(18), dp(14));
            view.setBackground(new ColorDrawable(COLOR_PANEL));
            return view;
        }

        private TextView machineRow(int position, View convertView) {
            TextView view = convertView instanceof TextView ? (TextView) convertView : new TextView(MainActivity.this);
            Endpoint endpoint = endpoints.get(position);
            String state = statusById.get(endpoint.id);
            view.setText(endpoint.name);
            view.setSingleLine(true);
            return view;
        }
    }
}
