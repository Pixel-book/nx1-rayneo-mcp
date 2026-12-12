package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.IdentityHashMap;
import java.util.Iterator;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.SynchronousQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Verified build layouts. One authorized utterance, one IPC execution, a bounded same-turn mirror reply. */
public final class VoiceWechat {
    private static final Object LOCK = new Object();
    private static final long DEADLINE_MS = 18_000L;
    private static final long ASR_TTL_MS = 30_000L;
    private static final int MAX_LISTENERS = 8;
    private static final IdentityHashMap<Object, Record> records = new IdentityHashMap<>();
    private static final ThreadPoolExecutor workers = new ThreadPoolExecutor(0, 2, 15L, TimeUnit.SECONDS,
            new SynchronousQueue<Runnable>(), task -> {
                Thread thread = new Thread(task, "NX1-VoiceWechat");
                thread.setDaemon(true); return thread;
            }, new ThreadPoolExecutor.AbortPolicy());
    private static Context context;
    private static boolean attempted;
    private static String installation = "not_installed";
    private static int hookCount;
    private static long generation, claimed, replies, transports, cancellations, deadlines, late, errors;
    private static String lastTrace = "", lastState = "";
    private static Object lastSent = JSONObject.NULL;
    private static Field parentField, dialogField, runningField, listenerField, configStoreField;
    private static Method nlpMethod, linkMethod;

    private VoiceWechat() {}

    public static void install(Context host, ClassLoader loader) {
        synchronized (LOCK) {
            if (attempted) return;
            attempted = true;
            ArrayList<XC_MethodHook.Unhook> installed = new ArrayList<>();
            try {
                if (!OfficialIdentity.HOST.equals(host.getPackageName())
                        || OfficialIdentity.verifiedUid(host) != android.os.Process.myUid())
                    throw new IllegalStateException("host_rejected");
                OfficialIdentity.Layout layout = OfficialIdentity.layout(host);
                Class<?> listener = Class.forName(layout.listener, false, loader);
                Class<?> manager = Class.forName(layout.manager, false, loader);
                Class<?> nlp = Class.forName("com.rayneo.airuntime.controller.NlpResult", false, loader);
                Class<?> controller = Class.forName("com.rayneo.airuntime.controller.AssistantController", false, loader);
                Class<?> config = Class.forName("com.rayneo.airuntime.controller.RayNeoAiConfig", false, loader);
                Class<?> configStore = Class.forName(layout.configStore, false, loader);
                Class<?> linkType = Class.forName("com.rayneo.airuntime.controller.LinkType", false, loader);
                Class<?> helper = Class.forName(layout.transport, false, loader);
                Class<?> payload = Class.forName("com.rayneo.rayneo_venus_sdk_plugin.SkillPayloadTransportPayload", false, loader);
                parentField = field(listener, "a", manager);
                dialogField = field(manager, "y", String.class);
                runningField = field(manager, "z", boolean.class);
                listenerField = field(manager, "R", listener);
                configStoreField = field(manager, "a", configStore);
                linkMethod = method(configStore, "h", linkType);
                nlpMethod = method(listener, "onNlpResult", void.class, nlp);
                Method[] methods = {
                    method(listener, "onAsrResult", void.class, String.class, boolean.class, String.class),
                    nlpMethod,
                    method(listener, "onAudioRecordStart", void.class),
                    method(listener, "onError", void.class, int.class, String.class),
                    method(listener, "onVadStatusChange", void.class, int.class),
                    method(manager, "q", void.class, String.class),
                    method(manager, "n", boolean.class),
                    method(manager, "v", void.class, String.class, boolean.class, boolean.class),
                    method(controller, "destroyWorkflow", boolean.class, config),
                    method(controller, "release", boolean.class),
                    method(helper, "r", void.class, helper, payload)
                };
                String[] stages = {"asr", "nlp", "record_start", "error", "vad",
                                   "reset", "prepare", "stop", "destroy", "release", "payload"};
                Context application = host.getApplicationContext();
                context = application != null ? application : host;
                for (int i = 0; i < methods.length; i++) {
                    final String stage = stages[i];
                    installed.add(XposedBridge.hookMethod(methods[i], new XC_MethodHook() {
                        @Override protected void beforeHookedMethod(MethodHookParam p) {
                            try { before(stage, p); }
                            catch (Throwable ignored) {
                                synchronized (LOCK) { errors++; if (!"payload".equals(stage)) invalidateLocked(p.thisObject); }
                            }
                        }
                    }));
                }
                hookCount = installed.size(); installation = "installed";
            } catch (Throwable ignored) {
                for (XC_MethodHook.Unhook hook : installed) {
                    try { hook.unhook(); } catch (Throwable ignoredAgain) { }
                }
                records.clear(); context = null; hookCount = 0; errors++; installation = "unavailable";
            }
            VoiceTrace.reportExternal("installed".equals(installation) ? "wechat_hook_ready" : "wechat_hook_unavailable",
                    UUID.randomUUID().toString().replace("-", "").substring(0, 16), 0);
        }
    }

    private static Field field(Class<?> owner, String name, Class<?> type) throws Exception {
        Field result = owner.getDeclaredField(name);
        if (result.getType() != type) throw new NoSuchFieldException();
        result.setAccessible(true); return result;
    }
    private static Method method(Class<?> owner, String name, Class<?> result, Class<?>... args) throws Exception {
        Method method = owner.getDeclaredMethod(name, args);
        if (method.getReturnType() != result) throw new NoSuchMethodException();
        method.setAccessible(true); return method;
    }

    private static void before(String stage, XC_MethodHook.MethodHookParam p) throws Exception {
        synchronized (LOCK) {
            if (!"installed".equals(installation)) return;
            if ("payload".equals(stage)) {
                payload(p.args[1]);
            } else if ("asr".equals(stage)) {
                onAsr(p.thisObject, (String)p.args[0], (Boolean)p.args[1], (String)p.args[2]);
            } else if ("nlp".equals(stage)) {
                if (onNlp(p.thisObject, p.args[0])) p.setResult(null);
            } else if ("vad".equals(stage)) {
                if (((Integer)p.args[0]).intValue() == 3) invalidateLocked(p.thisObject);
            } else if ("destroy".equals(stage)) {
                // Only the config currently owned by our captured manager is relevant.
                Iterator<Record> iterator = records.values().iterator();
                while (iterator.hasNext()) {
                    Record record = iterator.next();
                    Field config = record.manager.getClass().getDeclaredField("G"); config.setAccessible(true);
                    if (config.get(record.manager) == p.args[0]) { cancel(record); iterator.remove(); }
                }
            } else if ("release".equals(stage)) {
                invalidateLocked(null);
            } else {
                invalidateLocked(p.thisObject);
            }
        }
    }

    private static void onAsr(Object listener, String asr, boolean finished, String sid) throws Exception {
        Record previous = records.get(listener);
        if (previous != null && previous.pending != null) {
            // Repeated final callbacks of this exact utterance are harmless. Partial/new text is a boundary.
            if (finished && previous.asr.equals(asr) && previous.sid.equals(sid)) return;
            cancel(previous); records.remove(listener); previous = null;
        }
        if (!finished || !WechatVoiceClient.matchesCommand(asr) || sid == null || sid.trim().isEmpty()
                || sid.length() > 1024 || Looper.myLooper() == null) {
            if (previous != null) { cancel(previous); records.remove(listener); }
            return;
        }
        Object manager = parentField.get(listener);
        String dialog = (String)dialogField.get(manager);
        String link = link(manager);
        if (dialog == null || dialog.isEmpty() || dialog.length() > 1024
                || link.isEmpty() || !runningField.getBoolean(manager) || listenerField.get(manager) != listener) return;
        if (previous != null && previous.blocked && previous.asr.equals(asr) && previous.sid.equals(sid)) return;
        if (previous != null) { cancelQuiet(previous); records.remove(listener); }
        if (records.size() >= MAX_LISTENERS) return;
        final Record record = new Record(listener, manager, ++generation, asr, sid, dialog, link, Looper.myLooper());
        records.put(listener, record);
        record.cleanup = () -> {
            synchronized (LOCK) {
                if (records.get(listener) == record && record.pending == null) {
                    cancelQuiet(record); records.remove(listener);
                }
            }
        };
        if (!record.handler.postDelayed(record.cleanup, ASR_TTL_MS + 1L)) records.remove(listener);
    }

    private static boolean onNlp(Object listener, Object original) throws Exception {
        Record record = records.get(listener);
        if (record == null || original == null || record.blocked) return false;
        String sid = string(original, "getSessionId"), query = string(original, "getQuery");
        Pending pending = record.pending;
        if (pending == null && (!record.sid.equals(sid) || !record.asr.equals(query))) return false;
        if (!recordCurrent(record) || Looper.myLooper() != record.looper) {
            cancel(record); records.remove(listener); return false;
        }
        if (read(original, "getCommand") != null) {
            cancel(record); record.blocked = true; return false;
        }
        int round = ((Integer)read(original, "getRound")).intValue();
        String nlpDialog = string(original, "getDialogId");
        if (pending != null) {
            if (pending.round == round && record.sid.equals(sid) && pending.nlpDialog.equals(nlpDialog)
                    && (record.asr.equals(query) || query.trim().isEmpty())) return true;
            cancel(record); record.blocked = true; return false;
        }
        if (SystemClock.elapsedRealtime() - record.asrAt > ASR_TTL_MS
                || !nlpDialog.isEmpty() && !record.dialog.equals(nlpDialog)) return false;
        String id = WechatVoiceClient.requestId(record.sid, record.dialog, round, record.asr);
        Object template = copy(original, ""); // Own immutable-by-convention snapshot before leaving callback.
        pending = new Pending(record, round, nlpDialog, id, template);
        record.pending = pending; claimed++; lastTrace = pending.trace; lastState = "pending"; lastSent = JSONObject.NULL;
        report(pending, "wechat_claimed");
        final Pending submitted = pending;
        pending.timeout = () -> timeout(submitted);
        if (!pending.handler.postDelayed(pending.timeout, DEADLINE_MS)) {
            fail(pending); record.blocked = true; return false;
        }
        try { workers.execute(() -> execute(submitted)); }
        catch (RejectedExecutionException busy) {
            // No provider call was queued. A bound fixed fallback still ends the owned local response.
            pending.handler.post(() -> finish(submitted, WechatVoiceClient.unconfirmed(submitted.id), false));
        }
        return true;
    }

    private static void execute(Pending pending) {
        synchronized (LOCK) {
            if (!current(pending)) { dropped(pending); forgetOwned(pending); return; }
            if (SystemClock.elapsedRealtime() >= pending.deadline) { dropped(pending); return; }
            pending.executionStarted = true;
        }
        JSONObject result;
        try {
            Record record = pending.record;
            result = WechatVoiceClient.execute(context, record.sid, record.dialog, pending.round, record.asr, pending.deadline);
        } catch (Throwable ignored) { result = WechatVoiceClient.unconfirmed(pending.id); }
        final JSONObject response = result;
        if (!pending.handler.post(() -> finish(pending, response, false))) {
            synchronized (LOCK) { fail(pending); }
        }
    }

    private static void timeout(Pending pending) {
        synchronized (LOCK) {
            if (!current(pending)) { forgetOwned(pending); return; }
            if (pending.delivered) { cancelQuiet(pending.record); records.remove(pending.record.listener); return; }
            deadlines++; pending.expired = true; report(pending, "wechat_deadline");
            finish(pending, WechatVoiceClient.unconfirmed(pending.id), true);
        }
    }

    private static void finish(Pending pending, JSONObject result, boolean timeout) {
        synchronized (LOCK) {
            if (!current(pending)) { dropped(pending); forgetOwned(pending); return; }
            if (pending.delivered || pending.delivering
                    || Looper.myLooper() != pending.record.looper
                    || !timeout && (pending.expired || SystemClock.elapsedRealtime() >= pending.deadline)) {
                dropped(pending); return;
            }
            try {
                if (result == null || !pending.id.equals(result.opt("idempotencyKey"))) {
                    report(pending, "wechat_failed"); result = WechatVoiceClient.unconfirmed(pending.id);
                }
                Object sent = result.opt("sent");
                String text = result.optString("display_text", "");
                String state = result.optString("state", "");
                if (text.isEmpty() || text.length() > 160 || !state.matches("[a-z_]{1,64}")
                        || !(sent instanceof Boolean) && sent != JSONObject.NULL
                        || Boolean.TRUE.equals(sent) && (!"sent".equals(state)
                            || result.optString("chatId", "").isEmpty()
                            || !result.optString("approvalId", "").matches("[A-Za-z0-9_-]{24}"))) {
                    report(pending, "wechat_failed"); result = WechatVoiceClient.unconfirmed(pending.id);
                    text = result.optString("display_text", ""); state = "unconfirmed"; sent = JSONObject.NULL;
                }
                if (!pending.id.equals(WechatVoiceClient.requestId(pending.record.sid, pending.record.dialog,
                        pending.round, pending.record.asr))) { fail(pending); return; }
                lastState = state; lastSent = sent; report(pending, "wechat_result_ready");
                Object reply = copy(pending.template, text);
                pending.replyText = text;
                pending.delivering = true;
                XposedBridge.invokeOriginalMethod(nlpMethod, pending.record.listener, new Object[]{reply});
                pending.delivering = false; pending.delivered = true; replies++;
                report(pending, "wechat_reply_returned");
                // Completion has no SID/round and always stays with the original app. Never replay it.
                if (timeout && current(pending)) retireLater(pending);
            } catch (Throwable ignored) { pending.delivering = false; fail(pending); }
        }
    }

    private static void retireLater(Pending pending) {
        if (pending.cleanup != null) pending.handler.removeCallbacks(pending.cleanup);
        pending.cleanup = () -> {
            synchronized (LOCK) {
                if (records.get(pending.record.listener) == pending.record && pending.record.pending == pending) {
                    cancelQuiet(pending.record); records.remove(pending.record.listener);
                }
            }
        };
        pending.handler.postDelayed(pending.cleanup, 2000L);
    }

    private static boolean recordCurrent(Record record) throws Exception {
        return records.get(record.listener) == record && parentField.get(record.listener) == record.manager
                && listenerField.get(record.manager) == record.listener && runningField.getBoolean(record.manager)
                && record.dialog.equals(dialogField.get(record.manager)) && record.link.equals(link(record.manager));
    }
    private static void payload(Object payload) throws Exception {
        for (Record record : records.values()) {
            Pending pending = record.pending;
            if (pending == null || !pending.delivering || pending.renderReported || !current(pending)
                    || Looper.myLooper() != record.looper) continue;
            if (!record.dialog.equals(string(payload, "getSid"))) continue;
            Object answer = read(payload, "getAnswer");
            if (answer != null && pending.replyText.equals(string(answer, "getText"))
                    && Boolean.TRUE.equals(read(answer, "isFinal"))) {
                pending.renderReported = true; transports++;
                report(pending, "wechat_render_called");
                return; // Entry into x1.r is not a Bluetooth/lens acknowledgement.
            }
        }
    }
    private static String link(Object manager) throws Exception {
        Object result = linkMethod.invoke(configStoreField.get(manager));
        if (!(result instanceof Enum<?>)) return "";
        String name = ((Enum<?>)result).name();
        // These are the exact non-RAYCLAW branches in 554's Java completion callback.
        return "AUTO".equals(name) || "ALI".equals(name) || "RAYNEO".equals(name) ? name : "";
    }
    private static boolean current(Pending pending) {
        try {
            return !pending.cancelled && pending.record.pending == pending
                    && pending.generation == pending.record.generation && recordCurrent(pending.record);
        } catch (Throwable ignored) { return false; }
    }

    public static void invalidate(Object owner) { synchronized (LOCK) { invalidateLocked(owner); } }
    private static void invalidateLocked(Object owner) {
        Iterator<Record> iterator = records.values().iterator();
        while (iterator.hasNext()) {
            Record record = iterator.next();
            if (owner == null || record.listener == owner || record.manager == owner) {
                cancel(record); iterator.remove();
            }
        }
    }
    private static void cancelQuiet(Record record) {
        Pending pending = record.pending;
        if (pending != null) {
            pending.cancelled = true;
            if (pending.timeout != null) pending.handler.removeCallbacks(pending.timeout);
            if (pending.cleanup != null) pending.handler.removeCallbacks(pending.cleanup);
        }
        record.pending = null; record.blocked = true;
    }
    private static void forgetOwned(Pending pending) {
        if (records.get(pending.record.listener) == pending.record && pending.record.pending == pending) {
            cancelQuiet(pending.record); records.remove(pending.record.listener);
            if (pending.record.cleanup != null) pending.record.handler.removeCallbacks(pending.record.cleanup);
        }
    }
    private static void cancel(Record record) {
        Pending pending = record.pending;
        if (pending != null && !pending.cancelled && !pending.delivered) {
            cancellations++; report(pending, "wechat_cancelled");
        }
        cancelQuiet(record);
    }
    private static void dropped(Pending pending) {
        if (!pending.lateReported) { pending.lateReported = true; late++; report(pending, "wechat_late_dropped"); }
    }
    private static void fail(Pending pending) {
        errors++; report(pending, "wechat_failed");
        cancelQuiet(pending.record);
        if (records.get(pending.record.listener) == pending.record) records.remove(pending.record.listener);
    }
    private static void report(Pending pending, String phase) {
        VoiceTrace.reportExternal(phase, pending.trace, ++pending.reportSequence);
    }
    private static Object read(Object object, String name) throws Exception {
        return object.getClass().getMethod(name).invoke(object);
    }
    private static String string(Object object, String name) throws Exception {
        Object result = read(object, name); return result instanceof String ? (String)result : "";
    }
    private static Object copy(Object original, String answer) throws Exception {
        Class<?> type = original.getClass(); Object clone = type.getDeclaredConstructor().newInstance();
        for (String suffix : new String[]{"Sub", "DialogId", "SessionId", "Domain", "Intent", "Round", "Query",
                "Answer", "Spoken", "Finished", "HasNextRound", "RawData", "Offline", "Command"}) {
            Method getter = type.getMethod("get" + suffix); Object value = getter.invoke(original);
            if ("Answer".equals(suffix) || "Spoken".equals(suffix)) value = answer;
            else if ("Domain".equals(suffix) || "Intent".equals(suffix)) value = "chat";
            else if ("Finished".equals(suffix)) value = Boolean.TRUE;
            else if ("RawData".equals(suffix)) value = "";
            else if ("Command".equals(suffix)) value = null;
            type.getMethod("set" + suffix, getter.getReturnType()).invoke(clone, value);
        }
        return clone;
    }

    public static JSONObject status() {
        synchronized (LOCK) {
            JSONObject out = new JSONObject(); int pending = 0;
            for (Record record : records.values()) if (record.pending != null && !record.pending.delivered) pending++;
            try {
                out.put("installation", installation).put("hooks", hookCount).put("pending", pending)
                        .put("claimed", claimed).put("reply_returned", replies).put("transport_entries", transports)
                        .put("completion_policy", "passthrough")
                        .put("display_cancelled", cancellations).put("deadline", deadlines).put("late_dropped", late)
                        .put("errors", errors).put("workers_active", workers.getActiveCount())
                        .put("last_trace", lastTrace).put("last_result_state", lastState).put("last_result_sent", lastSent)
                        .put("glasses_confirmation", "unobserved");
            } catch (Exception ignored) { }
            return out;
        }
    }

    private static final class Record {
        final Object listener, manager;
        final long generation, asrAt;
        final String asr, sid, dialog, link;
        final Looper looper;
        final Handler handler;
        Runnable cleanup;
        Pending pending;
        boolean blocked;
        Record(Object listener, Object manager, long generation, String asr, String sid, String dialog, String link, Looper looper) {
            this.listener=listener; this.manager=manager; this.generation=generation; this.asr=asr;
            this.sid=sid; this.dialog=dialog; this.link=link; this.looper=looper; this.handler=new Handler(looper);
            this.asrAt=SystemClock.elapsedRealtime();
        }
    }
    private static final class Pending {
        final Record record;
        final long generation, deadline;
        final int round;
        final String nlpDialog, id, trace;
        final Object template;
        final Handler handler;
        Runnable timeout, cleanup;
        String replyText = "";
        int reportSequence;
        boolean executionStarted, delivering, delivered, cancelled, expired, lateReported, renderReported;
        Pending(Record record, int round, String nlpDialog, String id, Object template) {
            this.record=record; this.generation=record.generation; this.round=round; this.nlpDialog=nlpDialog;
            this.id=id; this.trace=id.substring(3,19); this.template=template;
            this.deadline=SystemClock.elapsedRealtime()+DEADLINE_MS; this.handler=new Handler(record.looper);
        }
    }
}
