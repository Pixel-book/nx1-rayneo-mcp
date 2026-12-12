package io.seagull.nx1.display;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;
import android.text.TextUtils;

final class ReplySummaryNotice {
    private static final String CHANNEL = "reply_summary";
    static final String TAG = "reply-summary";
    static final int ID = 0x4e5831;
    private static final int ICON = android.R.drawable.ic_dialog_info;

    static boolean post(Context app, ReplySummary summary) {
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        if (!manager.areNotificationsEnabled()) return false;
        NotificationChannel channel = new NotificationChannel(CHANNEL, "待回复摘要", NotificationManager.IMPORTANCE_DEFAULT);
        channel.setLockscreenVisibility(Notification.VISIBILITY_SECRET);
        manager.createNotificationChannel(channel);
        if (manager.getNotificationChannel(CHANNEL).getImportance() == NotificationManager.IMPORTANCE_NONE) return false;
        Notification redacted = new Notification.Builder(app, CHANNEL).setSmallIcon(ICON)
                .setContentTitle("雷鸟扩展").setContentText("解锁后查看摘要").build();
        String brief = summary.lines.length == 0 ? "本次没有查到待回复。" : TextUtils.join("\n", summary.lines);
        Notification.Builder notice = new Notification.Builder(app, CHANNEL).setSmallIcon(ICON)
                .setContentTitle(summary.title).setContentText(brief).setCategory(Notification.CATEGORY_STATUS)
                .setVisibility(Notification.VISIBILITY_SECRET).setPublicVersion(redacted)
                .setOnlyAlertOnce(true).setAutoCancel(true).setTimeoutAfter(60000);
        if (summary.lines.length > 0) {
            Notification.InboxStyle style = new Notification.InboxStyle();
            for (String line : summary.lines) style.addLine(line);
            notice.setStyle(style);
        }
        try { manager.notify(TAG, ID, notice.build()); return true; }
        catch (SecurityException denied) { return false; }
    }
}
