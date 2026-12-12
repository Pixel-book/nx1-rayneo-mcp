package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Process;
import org.json.JSONException;
import org.json.JSONObject;

final class SchoolHostAccess {
    static final Uri URI = Uri.parse("content://io.seagull.nx1.rayneobridge.school/next-class");
    private static final int READ = Intent.FLAG_GRANT_READ_URI_PERMISSION;
    private static final int WRITE = Intent.FLAG_GRANT_WRITE_URI_PERMISSION;
    private static final String OPT_IN = "allow_host";

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("school_access", Context.MODE_PRIVATE);
    }

    static synchronized void setEnabled(Context context, boolean enabled) {
        if (enabled && OfficialIdentity.verifiedUid(context) < 0) throw new SecurityException("host_unverified");
        SharedPreferences state = prefs(context);
        if (enabled) {
            context.grantUriPermission(OfficialIdentity.HOST, URI, READ);
            if (!state.edit().putBoolean(OPT_IN, true).commit()) {
                context.revokeUriPermission(OfficialIdentity.HOST, URI, READ | WRITE);
                throw new IllegalStateException("save_failed");
            }
        } else {
            boolean saved = state.edit().putBoolean(OPT_IN, false).commit();
            context.revokeUriPermission(OfficialIdentity.HOST, URI, READ | WRITE);
            if (!saved) throw new IllegalStateException("save_failed");
        }
    }

    static synchronized void restore(Context context) {
        if (prefs(context).getBoolean(OPT_IN, false) && OfficialIdentity.verifiedUid(context) >= 0) {
            context.grantUriPermission(OfficialIdentity.HOST, URI, READ);
        }
    }

    static synchronized JSONObject status(Context context) throws JSONException {
        int host = OfficialIdentity.verifiedUid(context);
        return new JSONObject().put("enabled", prefs(context).getBoolean(OPT_IN, false))
                .put("host_verified", host >= 0).put("host_uid", host).put("module_uid", Process.myUid());
    }

    static synchronized void requireReader(Context context, int pid, int uid, String caller) {
        if (!OfficialIdentity.HOST.equals(caller) || !prefs(context).getBoolean(OPT_IN, false)
                || uid != OfficialIdentity.verifiedUid(context) || pid <= 0
                || context.checkUriPermission(URI, pid, uid, READ) != PackageManager.PERMISSION_GRANTED) {
            throw new SecurityException("host_read_denied");
        }
    }
}
