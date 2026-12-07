package com.aichat.mobile;

import android.Manifest;
import android.content.Intent;
import android.os.Build;

import androidx.core.app.NotificationManagerCompat;
import androidx.core.content.ContextCompat;

import com.getcapacitor.JSObject;
import com.getcapacitor.PermissionState;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;

import java.net.URI;

@CapacitorPlugin(name = "RemoteKodingNotifications", permissions = {
    @Permission(alias = "notifications", strings = { Manifest.permission.POST_NOTIFICATIONS })
})
public class RemoteKodingNotificationsPlugin extends Plugin {
    @Override
    @PluginMethod
    public void checkPermissions(PluginCall call) {
        boolean enabled = NotificationManagerCompat.from(getContext()).areNotificationsEnabled();
        JSObject result = new JSObject();
        result.put("notifications", enabled ? "granted" : "denied");
        call.resolve(result);
    }

    @Override
    @PluginMethod
    public void requestPermissions(PluginCall call) {
        if (Build.VERSION.SDK_INT >= 33 && getPermissionState("notifications") != PermissionState.GRANTED) {
            requestPermissionForAlias("notifications", call, "notificationPermissionResult");
        } else {
            checkPermissions(call);
        }
    }

    @PermissionCallback
    private void notificationPermissionResult(PluginCall call) {
        checkPermissions(call);
    }

    @PluginMethod
    public void watch(PluginCall call) {
        String runId = call.getString("runId", "");
        String url = call.getString("url", "");
        String token = call.getString("token", "");
        try {
            URI uri = URI.create(url);
            if (!runId.matches("[a-f0-9]{32}") || token.isEmpty() || uri.getHost() == null
                || uri.getUserInfo() != null || !("https".equals(uri.getScheme()) || "http".equals(uri.getScheme()))
                || !uri.getPath().endsWith("/" + runId)) {
                call.reject("Invalid Koding run status address");
                return;
            }
            Intent intent = new Intent(getContext(), RemoteKodingMonitor.class);
            intent.putExtra("runId", runId).putExtra("url", url).putExtra("token", token);
            ContextCompat.startForegroundService(getContext(), intent);
            call.resolve();
        } catch (RuntimeException error) {
            call.reject("Android could not start Koding alerts");
        }
    }

    @PluginMethod
    public void unwatch(PluginCall call) {
        Intent intent = new Intent(getContext(), RemoteKodingMonitor.class).setAction(RemoteKodingMonitor.UNWATCH);
        intent.putExtra("runId", call.getString("runId", ""));
        try {
            getContext().startService(intent);
        } catch (IllegalStateException ignored) {
            // Android may already have stopped the service.
        }
        call.resolve();
    }

    @PluginMethod
    public void clear(PluginCall call) {
        getContext().stopService(new Intent(getContext(), RemoteKodingMonitor.class));
        call.resolve();
    }
}
