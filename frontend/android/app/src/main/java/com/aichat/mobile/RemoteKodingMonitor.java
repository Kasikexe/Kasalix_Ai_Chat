package com.aichat.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;

import androidx.core.app.NotificationCompat;
import androidx.core.app.ServiceCompat;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

public class RemoteKodingMonitor extends Service {
    static final String UNWATCH = "com.aichat.mobile.UNWATCH_KODING";
    private static final String RUNNING_CHANNEL = "koding-monitor";
    private static final String REPLY_CHANNEL = "koding-replies";
    private static final int RUNNING_NOTIFICATION = 4200;
    private final ConcurrentHashMap<String, Watch> watches = new ConcurrentHashMap<>();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ScheduledExecutorService executor = Executors.newSingleThreadScheduledExecutor();

    private static class Watch {
        final String id, url, token;
        final long started = SystemClock.elapsedRealtime();

        Watch(String id, String url, String token) {
            this.id = id;
            this.url = url;
            this.token = token;
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager manager = getSystemService(NotificationManager.class);
            manager.createNotificationChannel(new NotificationChannel(RUNNING_CHANNEL, "Koding background monitoring", NotificationManager.IMPORTANCE_LOW));
            manager.createNotificationChannel(new NotificationChannel(REPLY_CHANNEL, "Koding replies", NotificationManager.IMPORTANCE_DEFAULT));
        }
        executor.scheduleWithFixedDelay(this::poll, 0, 3, TimeUnit.SECONDS);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) {
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        String id = intent.getStringExtra("runId");
        if (UNWATCH.equals(intent.getAction())) {
            if (id != null) watches.remove(id);
            stopIfIdle();
            return START_NOT_STICKY;
        }
        Notification running = notification(RUNNING_CHANNEL, "Koding is running on your PC", "Watching for a reply")
            .setOngoing(true).setOnlyAlertOnce(true).build();
        ServiceCompat.startForeground(this, RUNNING_NOTIFICATION, running,
            Build.VERSION.SDK_INT >= 29 ? ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC : 0);
        if (id != null) watches.putIfAbsent(id, new Watch(id, intent.getStringExtra("url"), intent.getStringExtra("token")));
        stopIfIdle();
        return START_NOT_STICKY;
    }

    private NotificationCompat.Builder notification(String channel, String title, String text) {
        Intent launch = new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent open = PendingIntent.getActivity(this, 0, launch, PendingIntent.FLAG_IMMUTABLE);
        return new NotificationCompat.Builder(this, channel).setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle(title).setContentText(text).setContentIntent(open).setVisibility(NotificationCompat.VISIBILITY_PRIVATE);
    }

    private void poll() {
        for (Watch watch : watches.values()) {
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(watch.url).openConnection();
                connection.setInstanceFollowRedirects(false);
                connection.setConnectTimeout(4000);
                connection.setReadTimeout(4000);
                connection.setRequestProperty("Authorization", "Bearer " + watch.token);
                int code = connection.getResponseCode();
                if (code == 401 || code == 403 || (code == 404 && SystemClock.elapsedRealtime() - watch.started > 60_000)) {
                    finish(watch, null);
                }
                if (code != 200) continue;
                try (InputStream input = connection.getInputStream()) {
                    ByteArrayOutputStream body = new ByteArrayOutputStream();
                    byte[] buffer = new byte[512];
                    int count;
                    while ((count = input.read(buffer)) != -1) {
                        if (body.size() + count > 4096) break;
                        body.write(buffer, 0, count);
                    }
                    JSONObject status = new JSONObject(new String(body.toByteArray(), StandardCharsets.UTF_8));
                    if (!watch.id.equals(status.optString("id"))) continue;
                    switch (status.optString("status")) {
                        case "completed": finish(watch, "Your reply is ready."); break;
                        case "failed": finish(watch, "The run ended with an error on the PC."); break;
                        case "stopped": finish(watch, "The run was stopped."); break;
                        case "interrupted": finish(watch, "The PC server restarted before Koding finished."); break;
                    }
                }
            } catch (Exception ignored) {
                // The phone can lose Wi-Fi while the PC keeps working. Retry on the next poll.
            } finally {
                if (connection != null) connection.disconnect();
            }
        }
    }

    private void finish(Watch watch, String message) {
        main.post(() -> {
            if (!watches.remove(watch.id, watch)) return;
            if (message != null) {
                getSystemService(NotificationManager.class).notify(watch.id, 0,
                    notification(REPLY_CHANNEL, "Koding on your PC", message).setAutoCancel(true).build());
            }
            stopIfIdle();
        });
    }

    private void stopIfIdle() {
        if (!watches.isEmpty()) return;
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    @Override
    public void onTimeout(int startId, int foregroundServiceType) {
        stopSelf(startId);
    }

    @Override
    public void onDestroy() {
        watches.clear();
        executor.shutdownNow();
        main.removeCallbacksAndMessages(null);
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
