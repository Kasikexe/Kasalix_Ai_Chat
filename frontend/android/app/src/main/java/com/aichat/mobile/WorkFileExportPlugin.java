package com.aichat.mobile;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.util.Base64;

import androidx.activity.result.ActivityResult;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.IOException;
import java.io.OutputStream;

@CapacitorPlugin(name = "WorkFileExport")
public class WorkFileExportPlugin extends Plugin {
    private static final int MAX_BYTES = 20 * 1024 * 1024;
    @PluginMethod
    public void save(PluginCall call) {
        String name = call.getString("name", "");
        String format = call.getString("format", "");
        String content = call.getString("data", "");
        String mime = switch (format) {
            case "pptx" -> "application/vnd.openxmlformats-officedocument.presentationml.presentation";
            case "docx" -> "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
            case "xlsx" -> "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
            default -> null;
        };
        if (mime == null || name.isEmpty() || name.length() > 160 || name.contains("/") || name.contains("\\")
            || content.isEmpty() || content.length() > ((MAX_BYTES + 2) / 3) * 4) {
            call.reject("This Office file cannot be saved.");
            return;
        }
        Intent pickLocation = new Intent(Intent.ACTION_CREATE_DOCUMENT)
            .addCategory(Intent.CATEGORY_OPENABLE)
            .setType(mime)
            .putExtra(Intent.EXTRA_TITLE, name);
        startActivityForResult(call, pickLocation, "writeOfficeFile");
    }

    @ActivityCallback
    private void writeOfficeFile(PluginCall call, ActivityResult result) {
        if (call == null) return;
        Intent intent = result.getData();
        Uri target = intent == null ? null : intent.getData();
        if (result.getResultCode() != Activity.RESULT_OK || target == null) {
            call.resolve(new JSObject().put("saved", false));
            return;
        }
        try {
            byte[] data = Base64.decode(call.getString("data", ""), Base64.DEFAULT);
            if (data.length == 0 || data.length > MAX_BYTES) throw new IOException("Invalid file length");
            try (OutputStream output = getContext().getContentResolver().openOutputStream(target, "wt")) {
                if (output == null) throw new IOException("Could not open destination");
                output.write(data);
            }
            call.resolve(new JSObject().put("saved", true));
        } catch (IOException | IllegalArgumentException | SecurityException error) {
            call.reject("Could not save this Office file.", error);
        }
    }
}
