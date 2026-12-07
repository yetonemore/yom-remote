package com.reducednonsense.yomremote;

import android.app.Activity;
import android.net.Uri;

import androidx.browser.customtabs.CustomTabsIntent;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executor;
import java.util.concurrent.TimeUnit;

/**
 * Opens the Access sign-in in Chrome, then copies the app token into the
 * YOMG WebView as the CF_Authorization cookie.
 */
final class AccessBrowserSignIn {
    private static final String TRANSFER_USER_AGENT = "cloudflared/2026.3.0";
    private static final int MAX_ATTEMPTS = 2;
    private static final int POLL_ATTEMPTS = 8;
    private static final int POLL_READ_MS = 60_000;
    private static final int MAX_BODY = 64 * 1024;

    interface Host {
        void showMessage(String text);
        void loadInYomg(String url);
        void setAccessCookie(String cookieHeader);
        boolean stillOnYomg();
    }

    private final Executor probes;
    private final android.os.Handler mainHandler;
    private int attempts;
    private boolean running;
    private boolean webViewFallback;
    private volatile boolean cancelled;

    AccessBrowserSignIn(Executor probes, android.os.Handler mainHandler) {
        this.probes = probes;
        this.mainHandler = mainHandler;
    }

    void cancel() {
        cancelled = true;
    }

    /**
     * True when this navigation is consumed by Chrome.
     * False lets the WebView load the login page itself.
     */
    boolean handOff(Activity activity, String loginUrl, Host host) {
        if (webViewFallback || cancelled) return false;
        if (running) return true;
        if (attempts >= MAX_ATTEMPTS) return false;
        attempts++;
        running = true;
        host.showMessage("Opening Cloudflare sign-in in Chrome.");
        probes.execute(() -> run(activity, loginUrl, host));
        return true;
    }

    private void run(Activity activity, String loginUrl, Host host) {
        try {
            String aud = fetchAudience();
            if (cancelled) {
                running = false;
                return;
            }
            if (aud == null) {
                giveUp(host, loginUrl, "Cloudflare sign-in could not start. The sign-in page stays in the app.", true);
                return;
            }
            AccessBox box = AccessBox.generate();
            String cliUrl = AccessTransfer.buildCliUrl(
                    EndpointStore.YOMG_URL, aud, box.publicToken(), true);
            boolean[] opened = new boolean[] {false};
            CountDownLatch chrome = new CountDownLatch(1);
            mainHandler.post(() -> {
                try {
                    if (!cancelled && host.stillOnYomg()) {
                        opened[0] = openChrome(activity, cliUrl);
                    }
                    if (!opened[0]) {
                        webViewFallback = true;
                        running = false;
                        if (!cancelled && host.stillOnYomg()) {
                            host.showMessage("Chrome did not open. Sign-in stays in the app, and Google may refuse it there.");
                            host.loadInYomg(loginUrl);
                        }
                    }
                } finally {
                    chrome.countDown();
                }
            });
            boolean chromeReady = chrome.await(10, TimeUnit.SECONDS) && opened[0] && !cancelled;
            if (!chromeReady) {
                running = false;
                return;
            }
            byte[] tokenJson = poll(box);
            if (cancelled) {
                running = false;
                return;
            }
            if (tokenJson == null) {
                giveUp(host, loginUrl, unfinishedMessage(), false);
                return;
            }
            String json = new String(tokenJson, StandardCharsets.UTF_8);
            String appToken = AccessTransfer.appTokenFromTransfer(json);
            if (appToken == null) {
                giveUp(host, loginUrl, unfinishedMessage(), false);
                return;
            }
            String cookie = AccessTransfer.authorizationCookie(appToken);
            mainHandler.post(() -> {
                running = false;
                if (cancelled || !host.stillOnYomg()) return;
                host.setAccessCookie(cookie);
                host.loadInYomg(EndpointStore.YOMG_URL + "/");
                host.showMessage("Signed in. Opening YOMG.");
            });
        } catch (Exception error) {
            giveUp(host, loginUrl, unfinishedMessage(), true);
        }
    }

    private String unfinishedMessage() {
        if (attempts >= MAX_ATTEMPTS) {
            return "Cloudflare sign-in did not finish. The sign-in page stays in the app.";
        }
        return "Cloudflare sign-in did not finish. Tap Sign in with Cloudflare to try again.";
    }

    private void giveUp(Host host, String loginUrl, String message, boolean stayInWebView) {
        mainHandler.post(() -> {
            running = false;
            if (stayInWebView || attempts >= MAX_ATTEMPTS) {
                webViewFallback = true;
            }
            if (cancelled || !host.stillOnYomg()) return;
            host.showMessage(message);
            if (webViewFallback) host.loadInYomg(loginUrl);
        });
    }

    private static boolean openChrome(Activity activity, String url) {
        try {
            CustomTabsIntent tabs = new CustomTabsIntent.Builder().setShowTitle(true).build();
            tabs.launchUrl(activity, Uri.parse(url));
            return true;
        } catch (RuntimeException error) {
            return false;
        }
    }

    private static String fetchAudience() {
        HttpURLConnection connection = null;
        try {
            connection = (HttpURLConnection) new URL(EndpointStore.YOMG_URL + "/").openConnection();
            connection.setInstanceFollowRedirects(false);
            connection.setRequestMethod("HEAD");
            connection.setConnectTimeout(15_000);
            connection.setReadTimeout(15_000);
            connection.setRequestProperty(AccessTransfer.METADATA_HEADER, AccessTransfer.METADATA_HEADER_VALUE);
            connection.setRequestProperty("User-Agent", TRANSFER_USER_AGENT);
            connection.connect();
            String jwt = connection.getHeaderField(AccessTransfer.METADATA_RESPONSE_HEADER);
            return AccessTransfer.audienceFromMetadata(jwt, "gateway.example.com");
        } catch (Exception error) {
            return null;
        } finally {
            if (connection != null) connection.disconnect();
        }
    }

    private byte[] poll(AccessBox box) {
        String url = AccessTransfer.pollUrl(box.publicToken());
        for (int attempt = 0; attempt < POLL_ATTEMPTS && !cancelled; attempt++) {
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(url).openConnection();
                connection.setConnectTimeout(15_000);
                connection.setReadTimeout(POLL_READ_MS);
                connection.setRequestProperty("User-Agent", TRANSFER_USER_AGENT);
                int status = connection.getResponseCode();
                if (status >= 500) return null;
                if (status != 200) continue;
                byte[] body = readLimited(connection.getInputStream());
                String sender = connection.getHeaderField("service-public-key");
                if (body == null || sender == null || sender.isBlank()) return null;
                byte[] decoded;
                try {
                    decoded = Base64.getDecoder().decode(trimAscii(body));
                } catch (IllegalArgumentException error) {
                    return null;
                }
                return box.open(decoded, sender.trim());
            } catch (Exception error) {
                if (cancelled) return null;
            } finally {
                if (connection != null) connection.disconnect();
            }
        }
        return null;
    }

    private static byte[] trimAscii(byte[] body) {
        int start = 0;
        int end = body.length;
        while (start < end && body[start] <= ' ') start++;
        while (end > start && body[end - 1] <= ' ') end--;
        if (start == 0 && end == body.length) return body;
        byte[] copy = new byte[end - start];
        System.arraycopy(body, start, copy, 0, copy.length);
        return copy;
    }

    private static byte[] readLimited(InputStream input) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buffer = new byte[4096];
        int total = 0;
        int read;
        while ((read = input.read(buffer)) >= 0) {
            total += read;
            if (total > MAX_BODY) return null;
            out.write(buffer, 0, read);
        }
        return out.toByteArray();
    }
}
