package com.reducednonsense.yomremote;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;

import androidx.webkit.ProfileStore;
import androidx.webkit.WebViewFeature;

import java.io.IOException;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.concurrent.TimeUnit;

import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;

/**
 * Holds one WebSocket to the YOMG origin the app already signs in to.
 *
 * <p>Foreground type {@code remoteMessaging}: Android 15 stops a
 * {@code dataSync} foreground service after 6 hours in a day. This socket
 * has to stay up and it only carries turn messages, so remoteMessaging is
 * the type that fits. The ongoing notification is low importance. Turn
 * alerts use the separate {@code turns} channel.
 */
public final class TurnNotifyService extends Service {
    private static final String PREFS = "notify_state";
    private static final String KEY_SINCE = "since";
    private static final int ONGOING_ID = 7101;

    private final NotifySession session = new NotifySession();
    private HandlerThread thread;
    private Handler handler;
    private OkHttpClient http;
    private WebSocket socket;
    private int attempt;
    private boolean stopped;

    static void start(Context context) {
        Intent intent = new Intent(context, TurnNotifyService.class);
        if (Build.VERSION.SDK_INT >= 26) {
            context.startForegroundService(intent);
        } else {
            context.startService(intent);
        }
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        stopped = false;
        createChannels();
        Notification ongoing = listeningNotification();
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(
                    ONGOING_ID,
                    ongoing,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING);
        } else {
            startForeground(ONGOING_ID, ongoing);
        }
        ensureLoop();
        handler.post(this::connect);
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        stopped = true;
        if (socket != null) {
            socket.close(1000, null);
            socket = null;
        }
        if (thread != null) {
            thread.quitSafely();
            thread = null;
            handler = null;
        }
        stopForeground(STOP_FOREGROUND_REMOVE);
        super.onDestroy();
    }

    private void ensureLoop() {
        if (thread != null) return;
        thread = new HandlerThread("yomr-notify");
        thread.start();
        handler = new Handler(thread.getLooper());
        http = new OkHttpClient.Builder()
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(20, TimeUnit.SECONDS)
                .build();
    }

    private void connect() {
        if (stopped || handler == null) return;
        String url = NotifySession.webSocketUrl(EndpointStore.YOMG_URL);
        if (url == null) return;
        String cookie = readCookie();
        Request.Builder request = new Request.Builder().url(url);
        if (cookie != null && !cookie.isBlank()) {
            request.header("Cookie", cookie);
        }
        OkHttpClient sockets = http.newBuilder()
                .readTimeout(0, TimeUnit.MILLISECONDS)
                .pingInterval(30, TimeUnit.SECONDS)
                .build();
        WebSocket previous = socket;
        socket = null;
        if (previous != null) previous.cancel();
        socket = sockets.newWebSocket(request.build(), new WebSocketListener() {
            @Override
            public void onOpen(WebSocket webSocket, Response response) {
                postToLoop(() -> {
                    if (socket != webSocket) return;
                    attempt = 0;
                    catchUp(webSocket);
                });
            }

            @Override
            public void onMessage(WebSocket webSocket, String text) {
                postToLoop(() -> {
                    if (socket != webSocket) return;
                    onFrame(text);
                });
            }

            @Override
            public void onClosing(WebSocket webSocket, int code, String reason) {
                webSocket.close(1000, null);
            }

            @Override
            public void onFailure(WebSocket webSocket, Throwable failure, Response response) {
                postToLoop(() -> {
                    if (socket != webSocket) return;
                    scheduleReconnect();
                });
            }

            @Override
            public void onClosed(WebSocket webSocket, int code, String reason) {
                postToLoop(() -> {
                    if (socket != webSocket) return;
                    scheduleReconnect();
                });
            }
        });
    }

    private void onFrame(String text) {
        NotifySession.Event event = NotifySession.parseFrame(text);
        deliver(event);
    }

    private void catchUp(WebSocket webSocket) {
        if (stopped || socket != webSocket) return;
        String since = since();
        String url = NotifySession.eventsUrl(EndpointStore.YOMG_URL, since);
        if (url == null) return;
        Request.Builder request = new Request.Builder().url(url);
        String cookie = readCookie();
        if (cookie != null && !cookie.isBlank()) {
            request.header("Cookie", cookie);
        }
        try (Response response = http.newCall(request.build()).execute()) {
            if (!response.isSuccessful() || response.body() == null) return;
            String body = response.body().string();
            for (NotifySession.Event event : NotifySession.parseEvents(body)) {
                deliver(event);
            }
        } catch (IOException ignored) {
            // The socket stays up. The next reconnect fetches again.
        }
    }

    private void deliver(NotifySession.Event event) {
        if (event == null) return;
        rememberSince(event.timestamp);
        if (!session.shouldPost(event)) return;
        Endpoint match = NotifySession.matchMachine(event.machineId, new EndpointStore(this).load());
        String name = match == null ? event.machineId : match.name;
        NotificationManager manager = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager == null) return;
        manager.notify(event.id.hashCode(), turnNotification(event, name));
    }

    private void postToLoop(Runnable action) {
        Handler loop = handler;
        if (loop == null || stopped) return;
        loop.post(action);
    }

    private void scheduleReconnect() {
        if (stopped || handler == null) return;
        handler.removeCallbacks(reconnect);
        int waitFor = attempt++;
        handler.postDelayed(reconnect, NotifySession.backoffMs(waitFor));
    }

    private final Runnable reconnect = this::connect;

    private String readCookie() {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) return "";
        try {
            return ProfileStore.getInstance()
                    .getOrCreateProfile(EndpointStore.profileName(EndpointStore.YOMG_ID))
                    .getCookieManager()
                    .getCookie(EndpointStore.YOMG_URL);
        } catch (RuntimeException ex) {
            return "";
        }
    }

    private String since() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String stored = prefs.getString(KEY_SINCE, "");
        if (stored != null && !stored.isBlank()) return stored;
        String now = Instant.now().truncatedTo(ChronoUnit.SECONDS).toString();
        prefs.edit().putString(KEY_SINCE, now).apply();
        return now;
    }

    private void rememberSince(String timestamp) {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String next = NotifySession.laterTimestamp(prefs.getString(KEY_SINCE, ""), timestamp);
        if (next != null && !next.isBlank()) {
            prefs.edit().putString(KEY_SINCE, next).apply();
        }
    }

    private void createChannels() {
        NotificationManager manager = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (manager == null) return;
        NotificationChannel listening = new NotificationChannel(
                NotifySession.CHANNEL_LISTENING,
                NotifySession.CHANNEL_LISTENING_NAME,
                NotificationManager.IMPORTANCE_LOW);
        listening.setShowBadge(false);
        NotificationChannel turns = new NotificationChannel(
                NotifySession.CHANNEL_TURNS,
                NotifySession.CHANNEL_TURNS_NAME,
                NotificationManager.IMPORTANCE_DEFAULT);
        manager.createNotificationChannel(listening);
        manager.createNotificationChannel(turns);
    }

    private Notification listeningNotification() {
        return new Notification.Builder(this, NotifySession.CHANNEL_LISTENING)
                .setSmallIcon(R.drawable.ic_notify)
                .setContentTitle(NotifySession.LISTENING)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .build();
    }

    private Notification turnNotification(NotifySession.Event event, String machineName) {
        Intent open = new Intent(this, MainActivity.class);
        open.setAction(NotifySession.OPEN_TURN);
        open.putExtra(NotifySession.EXTRA_MACHINE, event.machineId);
        open.putExtra(NotifySession.EXTRA_PATH, event.path);
        open.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                | Intent.FLAG_ACTIVITY_SINGLE_TOP
                | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent pending = PendingIntent.getActivity(
                this,
                event.id.hashCode(),
                open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, NotifySession.CHANNEL_TURNS)
                .setSmallIcon(R.drawable.ic_notify)
                .setContentTitle(NotifySession.notificationTitle(machineName))
                .setContentText(NotifySession.notificationText(event))
                .setAutoCancel(true)
                .setContentIntent(pending)
                .build();
    }
}
