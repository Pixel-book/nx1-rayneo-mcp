package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.net.Uri;
import android.os.Bundle;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;
import java.util.HashSet;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import org.json.JSONArray;
import org.json.JSONObject;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Verified-build event probe; bounded metadata reports, no polling, audio capture, or message sending. */
public final class VoiceTrace {
    private static final String BASE = "com.rayneo.airuntime.controller.";
    private static final String PLUGIN = "com.rayneo.rayneo_venus_sdk_plugin.";
    static final String DIAGNOSTIC = "语音模块已接通。";
    private static final long TTL_MS = 120_000L;
    static final Object SUPPRESS_NLP = new Object();
    private static final String SALT = UUID.randomUUID().toString();
    private static final LinkedHashMap<String, Turn> turns = new LinkedHashMap<>();
    private static final LinkedHashMap<String, String> keys = new LinkedHashMap<>();
    private static final LinkedHashMap<String, Unmatched> unmatched = new LinkedHashMap<>();
    private static long unmatchedUntil;
    private static long nativeWindow;
    private static int nativeReports;
    private static final ArrayDeque<JSONObject> events = new ArrayDeque<>();
    private static final ArrayList<String> hooks = new ArrayList<>();
    private static boolean attempted;
    private static boolean diagnosticEnabled = true;
    private static long sequence;
    private static long matchedAsr, matchedNlp, replacements, dispatches, errors;
    private static String installation = "not_installed";
    private static Context reportContext;
    private static final ThreadPoolExecutor reports = new ThreadPoolExecutor(0, 1, 10L, TimeUnit.SECONDS,
            new ArrayBlockingQueue<Runnable>(32), runnable -> {
                Thread thread = new Thread(runnable, "NX1-VoiceTrace");
                thread.setDaemon(true);
                return thread;
            }, new ThreadPoolExecutor.DiscardPolicy());

    private VoiceTrace() {}

    public static synchronized void install(Context context, ClassLoader loader) {
        if (attempted) return;
        attempted = true;
        unmatchedUntil = now() + 300_000L;
        try {
            if (!OfficialIdentity.HOST.equals(context.getPackageName())
                    || OfficialIdentity.verifiedUid(context) != android.os.Process.myUid()) {
                installation = "host_rejected";
                return;
            }
            // LoadedApk.mApplication can still be null immediately after Application.attach.
            Context application = context.getApplicationContext();
            reportContext = application != null ? application : context;
            Class<?> controller = Class.forName(BASE + "AssistantController", false, loader);
            Class<?> nlp = Class.forName(BASE + "NlpResult", false, loader);
            OfficialIdentity.Layout layout = OfficialIdentity.layout(context);
            Class<?> listener = Class.forName(layout.listener, false, loader);
            Class<?> helper = Class.forName(layout.transport, false, loader);
            Class<?> payload = Class.forName(PLUGIN + "SkillPayloadTransportPayload", false, loader);
            // Build-specific descriptors are checked against the 554 and 579 DEX samples.
            hook(controller, "nativeOnAsrResult", new Class<?>[]{String.class, String.class, boolean.class, String.class}, "native_asr");
            hook(controller, "nativeOnNlpResult", new Class<?>[]{String.class, nlp}, "native_nlp");
            hook(controller, "nativeOnResponseComplete", new Class<?>[]{String.class}, "native_complete");
            hook(listener, "onAsrResult", new Class<?>[]{String.class, boolean.class, String.class}, "listener_asr");
            hook(listener, "onNlpResult", new Class<?>[]{nlp}, "listener_nlp");
            hook(listener, "onResponseComplete", new Class<?>[]{}, "listener_complete");
            hook(helper, "r", new Class<?>[]{helper, payload}, "payload_dispatch");
            installation = hooks.size() == 7 ? "installed" : hooks.isEmpty() ? "unavailable" : "partial";
        } catch (Throwable ignored) {
            installation = "unavailable";
            errors++;
        }
        // Only fixed metadata reaches the host log; never Throwable/message/toString on host objects.
        log("install=" + installation + " hooks=" + hooks.size());
        String phase = "installed".equals(installation) ? "hook_ready"
                : "partial".equals(installation) ? "hook_partial" : "hook_unavailable";
        try { enqueueReport(phase, UUID.randomUUID().toString().replace("-", "").substring(0, 16), 0); }
        catch (Throwable ignored) { errors++; }
    }

    private static void hook(Class<?> owner, String name, Class<?>[] args, final String stage) {
        try {
            Method method = owner.getDeclaredMethod(name, args);
            if (method.getReturnType() != void.class) throw new NoSuchMethodException();
            method.setAccessible(true);
            XposedBridge.hookMethod(method, new XC_MethodHook() {
                @Override protected void beforeHookedMethod(MethodHookParam param) {
                    try { before(stage, param); } catch (Throwable ignored) { failure(stage); }
                }
                @Override protected void afterHookedMethod(MethodHookParam param) {
                    // Completion must be observed after the official listener, not its queued JNI callback.
                    try {
                        if ("listener_complete".equals(stage)) listenerComplete(param.thisObject, param.hasThrowable());
                    } catch (Throwable ignored) { failure(stage); }
                }
            });
            hooks.add(stage);
        } catch (Throwable ignored) { errors++; }
    }

    private static void before(String stage, XC_MethodHook.MethodHookParam p) throws Exception {
        if ("native_asr".equals(stage)) {
            if (Boolean.TRUE.equals(p.args[2])) observeNativeFinal();
            asr((String)p.args[0], (String)p.args[1], (Boolean)p.args[2], (String)p.args[3], stage);
        }
        else if ("listener_asr".equals(stage)) asr(null, (String)p.args[0], (Boolean)p.args[1], (String)p.args[2], stage);
        else if ("native_nlp".equals(stage)) nlp((String)p.args[0], p.args[1], null, false);
        else if ("listener_nlp".equals(stage)) {
            Object replacement = nlp(null, p.args[0], p.thisObject, true);
            if (replacement == SUPPRESS_NLP) p.setResult(null);
            else p.args[0] = replacement;
        }
        else if ("native_complete".equals(stage)) nativeComplete((String)p.args[0]);
        else if ("payload_dispatch".equals(stage)) payload(p.args[1]);
    }

    private static synchronized void observeNativeFinal() {
        long tick=now();
        if (tick-nativeWindow>=60_000L) { nativeWindow=tick; nativeReports=0; }
        if (nativeReports>=16) return;
        nativeReports++;
        reportExternal("semantic_native_asr_final",UUID.randomUUID().toString().replace("-", "").substring(0,16),0);
    }

    public static synchronized void setDiagnosticEnabled(boolean enabled) {
        diagnosticEnabled = enabled;
        // A later enable cannot reuse a previously authorized ASR turn.
        turns.clear();
        keys.clear();
    }

    public static synchronized JSONObject status() {
        JSONObject result = new JSONObject();
        try {
            result.put("installation", installation).put("diagnostic_enabled", diagnosticEnabled)
                    .put("report_context_ready", reportContext != null)
                    .put("unmatched_sessions", unmatched.size()).put("unmatched_window_active", now() < unmatchedUntil)
                    .put("hooks", new JSONArray(hooks)).put("matched_asr", matchedAsr)
                    .put("matched_nlp", matchedNlp).put("diagnostic_replacements", replacements)
                    .put("payload_dispatch_entries", dispatches).put("errors", errors)
                    .put("events", new JSONArray(events)).put("observation_report_queue", reports.getQueue().size())
                    .put("diagnostic_wechat_sends", 0)
                    .put("glasses_confirmation", "unobserved");
        } catch (Exception ignored) { /* Return a bounded partial status instead of crashing host. */ }
        return result;
    }

    static synchronized void asr(String key, String text, boolean finished, String sid, String stage) {
        expire();
        String id = token(sid);
        if (key != null && !key.isEmpty() && !id.isEmpty()) {
            String keyToken = token(key);
            String previousId = keys.get(keyToken);
            if (previousId != null && !previousId.equals(id)) {
                Turn previous = turns.get(previousId);
                if (previous != null && !previous.closed) {
                    previous.finalDiagnostic = false;
                    previous.closed = true;
                    previous.listener = null;
                    event(previous, "asr_changed", "superseded_session", -1, false, previous.kind);
                }
                keys.remove(keyToken);
            }
        }
        String kind = classify(text);
        Turn turn = turns.get(id);
        if (kind == null) {
            if (finished) observeUnmatched(id, true);
            // A final correction or new utterance cancels this SID's pending diagnostic.
            if (turn != null && finished) {
                turn.finalDiagnostic = false;
                event(turn, "asr_changed", "not_test_command", -1, true, "other");
            }
            return;
        }
        if (id.isEmpty()) {
            event(null, stage, "missing_session", length(text), finished, kind);
            return;
        }
        if (turn == null || turn.closed) {
            turn = new Turn(++sequence, id, kind, now());
            turns.put(id, turn);
        }
        turn.kind = kind;
        turn.hasAsr = true;
        turn.finalDiagnostic = finished && "wechat_diagnostic".equals(kind);
        if (key != null && !key.isEmpty()) keys.put(token(key), id);
        matchedAsr++;
        event(turn, stage, "observed", length(text), finished, kind);
    }

    static synchronized Object nlp(String key, Object original, Object listener, boolean replace) throws Exception {
        if (original == null) return null;
        expire();
        String query = string(original, "getQuery");
        String kind = classify(query);
        String id = token(string(original, "getSessionId"));
        observeUnmatched(id, false);
        Turn turn = turns.get(id);
        if (turn != null && diagnosticEnabled && !turn.closed && turn.finalDiagnostic
                && turn.replaced && now() - turn.started <= TTL_MS) {
            int round = ((Integer) read(original, "getRound")).intValue();
            String dialog = token(string(original, "getDialogId"));
            // Only the already-claimed local diagnostic round may suppress trailing stream frames.
            if (round == turn.diagnosticRound && dialog.equals(turn.dialog)
                    && ("wechat_diagnostic".equals(kind) || query.trim().isEmpty())
                    && (!replace || listener == turn.listener)) {
                if (read(original, "getCommand") != null) {
                    turn.finalDiagnostic = false;
                    event(turn, "diagnostic_skipped", "command_present", -1, false, "other");
                    return original;
                }
                if (replace) {
                    event(turn, "diagnostic_suppressed", "same_round_after_local_final", 0, true, "chat");
                    return SUPPRESS_NLP;
                }
                return original; // Keep the native callback and its own lifecycle intact.
            }
            turn.finalDiagnostic = false;
            event(turn, "diagnostic_skipped", "round_or_query_changed", -1, false, "other");
            return original;
        }
        if (kind == null) {
            if (turn != null) {
                turn.finalDiagnostic = false;
                event(turn, replace ? "listener_nlp" : "native_nlp", "query_mismatch", -1, false, "other");
            }
            return original;
        }
        boolean finished = Boolean.TRUE.equals(read(original, "getFinished"));
        String tool = knownTool(string(original, "getDomain"), string(original, "getIntent"));
        matchedNlp++;
        if (id.isEmpty()) {
            event(null, replace ? "listener_nlp" : "native_nlp", "missing_session", length(query), finished, kind);
            return original;
        }
        if (turn == null) {
            turn = new Turn(++sequence, id, kind, now());
            turns.put(id, turn);
        }
        if (key != null && !key.isEmpty()) keys.put(token(key), id);
        turn.dialog = token(string(original, "getDialogId"));
        if (listener != null) turn.listener = listener;
        event(turn, replace ? "listener_nlp" : "native_nlp", turn.hasAsr ? "observed" : "asr_session_unmatched", length(query), finished, tool);
        if (!replace || !diagnosticEnabled || turn.closed || !turn.finalDiagnostic
                || !"wechat_diagnostic".equals(kind) || now() - turn.started > TTL_MS) return original;
        // A real client action needs its original request/result contract. This diagnostic does not execute it.
        if (read(original, "getCommand") != null) {
            turn.finalDiagnostic = false;
            event(turn, "diagnostic_skipped", "command_present", -1, finished, "other");
            return original;
        }
        int round = ((Integer) read(original, "getRound")).intValue();
        Object copy = diagnosticCopy(original);
        turn.replaced = true;
        turn.diagnosticRound = round;
        replacements++;
        event(turn, "diagnostic_replaced", "single_local_final", DIAGNOSTIC.length(), true, "chat");
        return copy;
    }

    /** Copy through verified public getters/setters; the original/native-owned object is untouched. */
    static Object diagnosticCopy(Object original) throws Exception {
        Class<?> type = original.getClass();
        Object copy = type.getDeclaredConstructor().newInstance();
        // This fixed local reply is complete now; upstream responseComplete does not synthesize NLP final.
        String answer = DIAGNOSTIC;
        for (String field : new String[]{"Sub", "DialogId", "SessionId", "Domain", "Intent", "Round", "Query", "Answer",
                "Spoken", "Finished", "HasNextRound", "RawData", "Offline", "Command"}) {
            Method getter = type.getMethod("get" + field);
            Object value = getter.invoke(original);
            if ("Answer".equals(field) || "Spoken".equals(field)) value = answer;
            else if ("Domain".equals(field) || "Intent".equals(field)) value = "chat";
            else if ("Finished".equals(field)) value = Boolean.TRUE;
            else if ("RawData".equals(field)) value = "";
            else if ("Command".equals(field)) value = null;
            type.getMethod("set" + field, getter.getReturnType()).invoke(copy, value);
        }
        return copy;
    }

    static synchronized void nativeComplete(String key) {
        expire();
        Turn turn = turns.get(keys.get(token(key)));
        if (turn != null) event(turn, "native_complete", "key_association_only", -1, true, turn.kind);
    }

    static synchronized void listenerComplete(Object listener, boolean failed) {
        expire();
        // No SID is supplied by this callback: label its association explicitly, never claim exact proof.
        for (Turn turn : turns.values()) if (turn.listener == listener && !turn.closed) {
            event(turn, "listener_complete", failed ? "host_threw" : "listener_association_only", -1, true, turn.kind);
            turn.closed = true;
            turn.finalDiagnostic = false;
            turn.listener = null;
        }
    }

    static synchronized void payload(Object payload) throws Exception {
        expire();
        Object answer = read(payload, "getAnswer");
        if (answer == null || !DIAGNOSTIC.equals(string(answer, "getText"))) return;
        String sid = token(string(payload, "getSid"));
        for (Turn turn : turns.values()) if (turn.replaced && (sid.equals(turn.id) || sid.equals(turn.dialog))) {
            dispatches++;
            event(turn, "payload_dispatch", "method_entered_not_delivery_ack", DIAGNOSTIC.length(),
                    Boolean.TRUE.equals(read(answer, "isFinal")), "chat");
            return;
        }
        event(null, "payload_dispatch", "diagnostic_payload_sid_unmatched", DIAGNOSTIC.length(), false, "chat");
    }

    static String classify(String text) {
        if (text == null || text.length() > 2048) return null;
        String normalized = text.trim().replaceAll("[。！？!?]+$", "").trim();
        if ("检查微信连接".equals(normalized)) return "wechat_diagnostic";
        if ("我下节课是什么".equals(normalized)) return "school_next_class";
        if (normalized.matches("给[^\\r\\n]{1,40}发微信说[^\\r\\n]+")) return "wechat_send_intent";
        return null;
    }

    private static String knownTool(String domain, String intent) {
        for (String value : new String[]{domain, intent}) {
            if ("chat".equals(value) || "llm".equals(value) || "calendar".equals(value)
                    || "schedule".equals(value) || "todo".equals(value) || "system_ctrl".equals(value)
                    || "wechat".equals(value)) return value;
        }
        return "other";
    }

    private static Object read(Object object, String getter) throws Exception { return object.getClass().getMethod(getter).invoke(object); }
    private static String string(Object object, String getter) throws Exception {
        Object value = read(object, getter);
        return value instanceof String ? (String)value : "";
    }
    private static int length(String text) { return text == null ? 0 : text.length(); }
    private static long now() { return System.nanoTime() / 1_000_000L; }
    private static String token(String value) {
        if (value == null || value.isEmpty() || value.length() > 2048) return "";
        try {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest((SALT + value).getBytes(StandardCharsets.UTF_8));
            StringBuilder result = new StringBuilder(24);
            for (int i = 0; i < 12; i++) result.append(String.format(java.util.Locale.ROOT, "%02x", hash[i] & 255));
            return result.toString();
        } catch (Exception ignored) { return ""; }
    }
    private static void expire() {
        java.util.Iterator<Map.Entry<String, Turn>> iterator = turns.entrySet().iterator();
        while (iterator.hasNext()) if (now() - iterator.next().getValue().started > TTL_MS) iterator.remove();
        while (turns.size() > 16) turns.remove(turns.keySet().iterator().next());
        java.util.Iterator<Map.Entry<String, String>> keyIterator = keys.entrySet().iterator();
        while (keyIterator.hasNext()) if (!turns.containsKey(keyIterator.next().getValue())) keyIterator.remove();
        while (keys.size() > 16) keys.remove(keys.keySet().iterator().next());
    }
    private static void event(Turn turn, String stage, String reason, int length, boolean finished, String tool) {
        try {
            JSONObject event = new JSONObject().put("at_ms", System.currentTimeMillis()).put("stage", stage)
                    .put("reason", reason).put("turn", turn == null ? 0 : turn.number)
                    .put("trace_id", turn == null ? "" : turn.reportId)
                    .put("sid_token", turn == null ? "" : turn.id).put("text_length", length)
                    .put("finished", finished).put("tool", tool);
            if (events.size() == 64) events.removeFirst();
            events.addLast(event);
            log(event.toString());
            report(turn, stage, finished);
        } catch (Throwable ignored) { errors++; }
    }
    private static synchronized void failure(String stage) { errors++; log("hook_error=" + stage); }
    private static void log(String line) {
        try { XposedBridge.log("NX1 VoiceTrace " + line); } catch (Throwable ignored) { /* LSPosed unavailable. */ }
    }
    private static void report(Turn turn, String stage, boolean finished) {
        if (turn == null || reportContext == null) return;
        final String phase;
        if (("native_asr".equals(stage) || "listener_asr".equals(stage)) && finished) phase = "asr_final";
        else if ("native_nlp".equals(stage) || "listener_nlp".equals(stage)) phase = "nlp_seen";
        else if ("diagnostic_replaced".equals(stage)) phase = "diagnostic_replaced";
        else if ("payload_dispatch".equals(stage)) phase = "render_called";
        else if ("listener_complete".equals(stage)) phase = "response_complete";
        else if ("asr_changed".equals(stage)) phase = "cancelled";
        else return;
        if (!turn.reported.add(phase)) return;
        final String id = turn.reportId;
        final int number = ++turn.reportSequence;
        enqueueReport(phase, id, number);
    }
    static void reportExternal(String phase, String id, int number) {
        if (phase == null || !phase.matches("(?:wechat_(hook_ready|hook_unavailable|claimed|completion_held|result_ready|reply_returned|render_called|completed|cancelled|deadline|late_dropped|failed)|semantic_(hook_ready|hook_unavailable|metadata_ready|metadata_hook_ready|metadata_hook_unavailable|claimed|result_ready|reply_returned|render_called|cancelled|deadline|late_dropped|failed|original_restored|asr_ready|model_ready|model_timeout|model_not_ready|model_rejected|model_start_failed|model_native_error|model_invalid_output|model_action_rejected|model_bridge_failure|model_incomplete|completion_held|completion_released|closed_without_nlp|executor_started|native_asr_final|nlp_dialog_mismatch|probe_(started|passed|native_error|failed|timeout|not_ready|skipped)|gate_(entered|partial|duplicate|sid|looper|input|dialog|link_auto|link_ali|link_rayneo|link_rayclaw|link_unknown|inactive|listener|capacity|accepted|exception)))")
                || id == null || !id.matches("[a-f0-9]{16}") || number < 0 || number > 1_000_000) return;
        try { enqueueReport(phase, id, number); }
        catch (Throwable ignored) { /* Metadata reporting must never change the host callback. */ }
    }

    static void reportNativeError(String phase, String id, int number, Integer nativeCode, String cloudCode, String errorStage) {
        if (phase == null || !phase.matches("semantic_(?:model_(timeout|not_ready|rejected|start_failed|native_error|invalid_output|action_rejected|bridge_failure|incomplete)|probe_(native_error|failed|timeout|not_ready|skipped))")
                || id == null || !id.matches("[a-f0-9]{16}") || number < 0 || number > 1_000_000
                || nativeCode == null || errorStage == null || !errorStage.matches("init|start|response")
                || (cloudCode != null && ((nativeCode != 8001 && nativeCode != 1009) || !cloudCode.matches("[A-Za-z0-9_.:-]{1,64}")))) return;
        try { enqueueReport(phase, id, number, nativeCode, cloudCode, errorStage); }
        catch (Throwable ignored) { /* Only bounded codes; never raw errors or model text. */ }
    }

    static void reportFailure(String phase, String id, int number, String failureCode) {
        if (!("semantic_probe_failed".equals(phase) || "semantic_model_action_rejected".equals(phase))
                || id == null || !id.matches("[a-f0-9]{16}") || number < 0 || number > 1_000_000
                || !ProbeFailureCodes.isAllowed(failureCode)) return;
        try { enqueueReport(phase, id, number, null, null, null, failureCode); }
        catch (Throwable ignored) { /* Fixed diagnostic only; host callback remains unchanged. */ }
    }

    private static void enqueueReport(final String phase, final String id, final int number) {
        enqueueReport(phase, id, number, null, null, null);
    }

    private static void enqueueReport(final String phase, final String id, final int number,
            final Integer nativeCode, final String cloudCode, final String errorStage) {
        enqueueReport(phase, id, number, nativeCode, cloudCode, errorStage, null);
    }

    private static void enqueueReport(final String phase, final String id, final int number,
            final Integer nativeCode, final String cloudCode, final String errorStage, final String failureCode) {
        final Context context = reportContext;
        if (context == null) return;
        reports.execute(() -> {
            try {
                Bundle args = new Bundle();
                args.putString("turn", id);
                args.putInt("sequence", number);
                if (nativeCode != null) {
                    args.putInt("native_code", nativeCode);
                    args.putString("error_stage", errorStage);
                    if (cloudCode != null) args.putString("cloud_code", cloudCode);
                }
                  if (failureCode != null) args.putString("failure_code", failureCode);
                context.getContentResolver().call(Uri.parse("content://io.seagull.nx1.rayneobridge.voice"), "voice_event", phase, args);
            } catch (Throwable ignored) { /* Best-effort metadata; never delay or alter the host callback. */ }
        });
    }
    private static void observeUnmatched(String sidToken, boolean finalAsr) {
        // Temporary diagnostic metadata only: no text, lengths, native IDs, actions, or timers.
        if (sidToken.isEmpty() || now() >= unmatchedUntil) return;
        Unmatched entry = unmatched.get(sidToken);
        if (finalAsr) {
            if (entry != null || unmatched.size() >= 4) return;
            entry = new Unmatched();
            unmatched.put(sidToken, entry);
            enqueueReport("asr_unmatched", entry.id, 1);
        } else if (entry != null && !entry.nlpReported) {
            entry.nlpReported = true;
            enqueueReport("nlp_unmatched", entry.id, 2);
        }
    }
    private static final class Unmatched {
        final String id = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        boolean nlpReported;
    }
    private static final class Turn {
        final long number, started;
        final String id;
        String kind, dialog = "";
        final String reportId = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        final HashSet<String> reported = new HashSet<>();
        int reportSequence;
        int diagnosticRound;
        boolean finalDiagnostic, replaced, closed, hasAsr;
        Object listener;
        Turn(long number, String id, String kind, long started) { this.number=number; this.id=id; this.kind=kind; this.started=started; }
    }
}
