package io.seagull.nx1.display;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import java.util.Map;

/** Fixed, time-bounded school reminders from the device's authenticated local bridge. */
public final class ClassNoticeReceiver extends BroadcastReceiver {
    private static final String CHANNEL = "school_bell";

    @Override public void onReceive(Context context, Intent intent) {
        String key = intent.getStringExtra("event_key");
        String title = intent.getStringExtra("title");
        long now = System.currentTimeMillis();
        long expiry = intent.getLongExtra("expires_at_ms", 0);
        if (!"io.seagull.nx1.display.SCHOOL_NOTICE".equals(intent.getAction()) || key == null
                || !key.matches("[a-f0-9]{64}") || title == null || title.trim().isEmpty()
                || title.codePointCount(0, title.length()) > 100 || title.matches("(?s).*[\\p{Cc}\\p{Zl}\\p{Zp}].*")) {
            setResult(1, "school_notice_invalid", null);
            return;
        }
        if (expiry <= now || expiry > now + 120000) {
            setResult(1, "school_notice_expired", null);
            return;
        }
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "下课提醒", NotificationManager.IMPORTANCE_DEFAULT));
        if (!manager.areNotificationsEnabled() || manager.getNotificationChannel(CHANNEL).getImportance() == NotificationManager.IMPORTANCE_NONE) {
            setResult(1, "school_notice_permission_required", null);
            return;
        }
        SharedPreferences receipts = context.getSharedPreferences(CHANNEL, Context.MODE_PRIVATE);
        if (receipts.getLong(key, 0) > now) {
            setResult(0, "already_posted", null);
            return;
        }
        Notification notice = new Notification.Builder(context, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle("下课提醒")
                .setContentText(title).setStyle(new Notification.BigTextStyle().bigText(title))
                .setVisibility(Notification.VISIBILITY_PRIVATE).setOnlyAlertOnce(true)
                .setAutoCancel(true).setTimeoutAfter(expiry - now).build();
        try {
            manager.notify(key, 1, notice);
            SharedPreferences.Editor update = receipts.edit();
            for (Map.Entry<String, ?> entry : receipts.getAll().entrySet()) {
                if (entry.getValue() instanceof Long && ((Long) entry.getValue()) <= now) update.remove(entry.getKey());
            }
            if (!update.putLong(key, now + 86400000L).commit()) {
                setResult(1, "school_notice_receipt_unavailable", null);
                return;
            }
            setResult(0, "posted_to_android", null);
        } catch (SecurityException e) {
            setResult(1, "school_notice_permission_required", null);
        }
    }
}
