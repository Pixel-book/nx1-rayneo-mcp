package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.SystemClock;

/** One fixed-text model probe per installed build, never a tool/voice/lens request. */
public final class OfficialAskAiSelfTest {
    private static final Object LOCK = new Object();
    private static final int BUILD = 18;
    private static final String TEXT = "检查微信连接情况";
    private static final String ID = WechatVoiceClient.requestId("nx1-selftest-v18", "official-supported-builds", "probe", TEXT);
    private static boolean scheduled, cancelled, done;
    private static int sequence;
    private static String state = "waiting_init";
    private static String lastFailureCode;
    private static OfficialAskAiBridge.Handle handle;
    private OfficialAskAiSelfTest() { }

    static void onRuntimeInitialized(Context context, OfficialAskAiBridge owner) {
        if (context == null || owner == null || owner != OfficialSemanticRuntime.bridge()) return;
        synchronized (LOCK) { if (!scheduled && !done) state = "waiting_metadata"; }
    }

    static void onMetadataReady(Context context, OfficialAskAiBridge owner) {
        if (context == null || owner == null || owner != OfficialSemanticRuntime.bridge()) return;
        synchronized (LOCK) {
            if (scheduled || done) return;
            if (!owner.hasMetadata()) { state = "waiting_metadata"; return; }
            if (!OfficialSemanticRuntime.isIdle(owner)) { state = "waiting_idle"; return; }
            scheduled = true;
            state = "claiming";
            Thread worker = new Thread(() -> run(context, owner), "NX1-AskAI-once");
            worker.setDaemon(true);
            try { worker.start(); }
            catch (RuntimeException unavailable) { finish("failed", null); }
        }
    }

    private static void run(Context context, OfficialAskAiBridge owner) {
        synchronized (LOCK) {
            if (done) return;
            if (cancelled) { finish("skipped", null); return; }
            if (owner != OfficialSemanticRuntime.bridge() || !owner.hasMetadata() || !OfficialSemanticRuntime.isIdle(owner)) {
                scheduled = false; state = owner.hasMetadata() ? "waiting_idle" : "waiting_metadata"; return;
            }
            try {
                SharedPreferences store = context.getSharedPreferences("nx1_official_askai_probe", Context.MODE_PRIVATE);
                if (store.getInt("build_version", 0) >= BUILD) { finish("skipped", null); return; }
                // The marker is durable before any model request, including a failed/busy attempt.
                if (!store.edit().putInt("build_version", BUILD).commit()) { finish("failed", null); return; }
                if (cancelled || owner != OfficialSemanticRuntime.bridge()) { finish("skipped", null); return; }
                state = "running";
                report("started", null);
                handle = owner.infer(TEXT, ID, SystemClock.elapsedRealtime() + 8000L, OfficialAskAiSelfTest::result);
                if (cancelled && handle != null) handle.cancel();
            } catch (RuntimeException | LinkageError unavailable) { finish("failed", null); }
        }
    }

    private static void result(OfficialAskAiBridge.Result result) {
        synchronized (LOCK) {
            if (done) return;
            if (cancelled) { finish("skipped", null); return; }
            if (result == null || !ID.equals(result.requestId)) { finish("failed", null); return; }
            if (result.errorCode == null && result.nativeCode == null && result.intent != null && VoiceIntent.WECHAT_STATUS.equals(result.intent.action)) {
                try {
                    if (VoiceIntent.validateAsr(TEXT).equals(result.intent.asrSha256)) { finish("passed", null); return; }
                } catch (VoiceIntent.ParseException invalid) { }
            }
            String phase = result.nativeCode != null ? "native_error"
                    : "deadline".equals(result.errorCode) ? "timeout"
                    : "busy".equals(result.errorCode) || "cancelled".equals(result.errorCode) ? "skipped"
                    : "host_replaced".equals(result.errorCode) || "host_not_ready".equals(result.errorCode)
                      || "server_config_unavailable".equals(result.errorCode) || "model_config_unavailable".equals(result.errorCode) ? "not_ready" : "failed";
            finish(phase, result);
        }
    }

    /** Called by the real audio-start observer. It never stops original recording or another task. */
    static void cancelForVoice() {
        SemanticReadDiagnostic.cancelForOriginal();
        synchronized (LOCK) {
            if (done || !scheduled) return;
            cancelled = true;
            if (handle != null) handle.cancel();
            if (scheduled) finish("skipped", null);
        }
    }
    static void cancelForOriginalRequest() { cancelForVoice(); }
    private static void finish(String outcome, OfficialAskAiBridge.Result result) {
        if (done) return;
        done = true; state = outcome;
        lastFailureCode = "failed".equals(outcome) ? failedCode(result) : null;
        report(outcome, result);
        handle = null;
    }
    private static void report(String phase, OfficialAskAiBridge.Result result) {
        if (result != null && result.nativeCode != null) {
            VoiceTrace.reportNativeError("semantic_probe_" + phase, ID.substring(3, 19), ++sequence,
                    result.nativeCode, result.cloudCode, result.errorStage);
        } else if ("failed".equals(phase)) {
            VoiceTrace.reportFailure("semantic_probe_failed", ID.substring(3, 19), ++sequence, lastFailureCode);
        } else VoiceTrace.reportExternal("semantic_probe_" + phase, ID.substring(3, 19), ++sequence);
    }
    private static String failedCode(OfficialAskAiBridge.Result result) {
        if (result == null || !ID.equals(result.requestId)) return "unknown";
        if (result.errorCode != null) return ProbeFailureCodes.normalize(result.errorCode);
        if (result.nativeCode == null && result.intent != null) {
            try {
                if (VoiceIntent.validateAsr(TEXT).equals(result.intent.asrSha256)
                        && !VoiceIntent.WECHAT_STATUS.equals(result.intent.action)) return "unexpected_intent";
            } catch (VoiceIntent.ParseException invalid) { }
        }
        return "unknown";
    }
    public static String status() { synchronized (LOCK) { return state; } }
    public static String failureCode() { synchronized (LOCK) { return lastFailureCode; } }
}
