package io.seagull.nx1.rayneobridge;

import android.app.Activity;
import android.app.Application;
import android.content.BroadcastReceiver;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.os.SystemClock;
import android.provider.DocumentsContract;
import android.provider.MediaStore;
import android.util.Base64;

import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import org.json.JSONObject;

import de.robv.android.xposed.IXposedHookLoadPackage;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;
import de.robv.android.xposed.XposedHelpers;
import de.robv.android.xposed.callbacks.XC_LoadPackage;

public final class OfficialBridge implements IXposedHookLoadPackage {
    private static final String HOST = OfficialIdentity.HOST;
    private static final String MAIN = "com.rayneo.venus.MainActivity";
    private static final String ACTION = "io.seagull.nx1.rayneobridge.LOCAL";
    private static final String FOLDER = Environment.DIRECTORY_DOWNLOADS + "/NX1-RAYNEO/";
    private static volatile boolean active;
    private static volatile long pickerHintUntil;

    @Override public void handleLoadPackage(XC_LoadPackage.LoadPackageParam load) {
        if (!HOST.equals(load.packageName) || !HOST.equals(load.processName)) return;
        XposedHelpers.findAndHookMethod(Application.class, "attach", Context.class, new XC_MethodHook() {
            @Override protected void afterHookedMethod(MethodHookParam param) {
                Context context = (Context) param.thisObject;
                try {
                    if (!active && verifiedHost(context)) {
                        context.registerReceiver(new LocalReceiver(), new IntentFilter(ACTION),
                                "android.permission.DUMP", null, Context.RECEIVER_EXPORTED);
                        active = true;
                        VoiceTrace.install(context, load.classLoader);
                        VoiceTrace.setDiagnosticEnabled(false);
                        OfficialSemanticRuntime.install(context, load.classLoader);
                        VoiceSemantic.install(context, load.classLoader);
                        XposedBridge.log("NX1 RayNeo: official bridge active, app code " + OfficialIdentity.layout(context).version);
                    }
                } catch (Exception e) {
                    XposedBridge.log("NX1 RayNeo: bridge unavailable, " + e.getClass().getSimpleName());
                }
            }
        });
        XposedHelpers.findAndHookMethod(Activity.class, "startActivityForResult", Intent.class,
                int.class, Bundle.class, new XC_MethodHook() {
            @Override protected void beforeHookedMethod(MethodHookParam param) {
                if (!active || !MAIN.equals(param.thisObject.getClass().getName())
                        || SystemClock.elapsedRealtime() > pickerHintUntil) return;
                Intent intent = (Intent) param.args[0];
                if (!documentPicker(intent)) return;
                Intent updated = new Intent(intent);
                updated.putExtra(DocumentsContract.EXTRA_INITIAL_URI, DocumentsContract.buildDocumentUri(
                        "com.android.externalstorage.documents", "primary:" + FOLDER.substring(0, FOLDER.length() - 1)));
                param.args[0] = updated;
                pickerHintUntil = 0;
                XposedBridge.log("NX1 RayNeo: official note picker initialized");
            }
        });
    }

    private static boolean verifiedHost(Context context) {
        return HOST.equals(context.getPackageName()) && OfficialIdentity.verifiedUid(context) == android.os.Process.myUid();
    }

    private static boolean documentPicker(Intent candidate) {
        if (candidate == null) return false;
        String action = candidate.getAction();
        if (!Intent.ACTION_OPEN_DOCUMENT.equals(action) && !Intent.ACTION_GET_CONTENT.equals(action)) return false;
        String[] types = candidate.getStringArrayExtra(Intent.EXTRA_MIME_TYPES);
        if ("text/plain".equals(candidate.getType())) return true;
        if (types == null) return false;
        for (String type : types) if ("text/plain".equals(type)) return true;
        return false;
    }

    private static final class LocalReceiver extends BroadcastReceiver {
        @Override public void onReceive(Context context, Intent intent) {
            if (!ACTION.equals(intent.getAction()) || !isOrderedBroadcast()) return;
            String operation = intent.getStringExtra("operation");
            try {
                JSONObject result = new JSONObject().put("package", HOST).put("version_code", OfficialIdentity.layout(context).version);
                if ("status".equals(operation)) {
                    result.put("active", true);
                    result.put("voice", VoiceTrace.status());
                    result.put("wechat_voice", VoiceSemantic.status());
                    result.put("issue_log", VoiceIssueLog.status());
                    result.put("semantic_model", OfficialSemanticRuntime.status());
                    result.put("semantic_model_cache", OfficialSemanticRuntime.cacheStatus());
                    result.put("semantic_probe", OfficialAskAiSelfTest.status());
                    String probeFailure = OfficialAskAiSelfTest.failureCode();
                    result.put("semantic_probe_failure_code", probeFailure == null ? JSONObject.NULL : probeFailure);
                } else if ("semantic_diagnostic_start".equals(operation)) {
                    result.put("diagnostic", SemanticReadDiagnostic.start(intent.getIntExtra("case", 0)));
                } else if ("semantic_diagnostic_status".equals(operation)) {
                    result.put("diagnostic", SemanticReadDiagnostic.status());
                } else if ("voice_diagnostic".equals(operation)) {
                    if (!intent.hasExtra("enabled")) throw new IllegalArgumentException("missing_enabled");
                    VoiceTrace.setDiagnosticEnabled(intent.getBooleanExtra("enabled", false));
                    result.put("voice", VoiceTrace.status());
                } else if ("stage_note".equals(operation)) {
                    Uri document = stageNote(context, intent);
                    pickerHintUntil = SystemClock.elapsedRealtime() + 90_000L;
                    result.put("state", "staged_for_official_import").put("document", document.toString());
                } else {
                    throw new IllegalArgumentException("operation_denied");
                }
                setResultData(Base64.encodeToString(result.toString().getBytes(StandardCharsets.UTF_8), Base64.NO_WRAP));
                setResultCode(0);
            } catch (Exception e) {
                setResultCode(1);
                setResultData(e instanceof IllegalArgumentException ? e.getMessage() : e.getClass().getSimpleName());
            }
        }
    }

    private static Uri stageNote(Context context, Intent intent) throws Exception {
        String title = intent.getStringExtra("title");
        String encoded = intent.getStringExtra("body");
        String operation = intent.getStringExtra("request_id");
        if (title == null || title.length() > 60 || !title.matches("[\\p{L}\\p{N} _()（）-]{1,60}")
                || encoded == null || encoded.length() > 28_000 || operation == null
                || !operation.matches("[0-9a-f]{12,32}")) {
            throw new IllegalArgumentException("invalid_note");
        }
        byte[] body = Base64.decode(encoded, Base64.NO_WRAP);
        if (body.length == 0) throw new IllegalArgumentException("empty_note");
        ContentResolver resolver = context.getContentResolver();
        Uri collection = MediaStore.Downloads.EXTERNAL_CONTENT_URI;
        String filename = title + "-" + operation.substring(0, 12) + ".txt";
        try (android.database.Cursor rows = resolver.query(collection, new String[]{MediaStore.Downloads._ID},
                MediaStore.Downloads.DISPLAY_NAME + "=? AND " + MediaStore.Downloads.RELATIVE_PATH + "=? AND "
                        + MediaStore.Downloads.IS_PENDING + "=0", new String[]{filename, FOLDER}, null)) {
            if (rows != null && rows.moveToFirst()) return Uri.withAppendedPath(collection, Long.toString(rows.getLong(0)));
        }
        ContentValues values = new ContentValues();
        values.put(MediaStore.Downloads.DISPLAY_NAME, filename);
        values.put(MediaStore.Downloads.MIME_TYPE, "text/plain");
        values.put(MediaStore.Downloads.RELATIVE_PATH, FOLDER);
        values.put(MediaStore.Downloads.IS_PENDING, 1);
        Uri document = resolver.insert(collection, values);
        if (document == null) throw new IllegalStateException("staging_failed");
        boolean published = false;
        try {
            try (OutputStream out = resolver.openOutputStream(document, "w")) {
                if (out == null) throw new IllegalStateException("staging_failed");
                out.write(body);
            }
            ContentValues finished = new ContentValues();
            finished.put(MediaStore.Downloads.IS_PENDING, 0);
            published = resolver.update(document, finished, null, null) == 1;
            if (!published) throw new IllegalStateException("staging_failed");
            return document;
        } finally {
            if (!published) resolver.delete(document, null, null);
        }
    }
}
