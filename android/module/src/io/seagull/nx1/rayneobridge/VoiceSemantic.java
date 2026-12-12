package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.ArrayDeque;
import java.util.IdentityHashMap;
import java.util.Iterator;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.SynchronousQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;
import org.json.JSONArray;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Undeployed typed semantic candidate. Send authority remains in the signed extension; original commands pass. */
public final class VoiceSemantic {
    private static final Object LOCK = new Object();
    // Native callbacks can hold the host's own lock before entering our hooks. Never invoke
    // the host while holding LOCK: drain on this same callback thread after its outer scope exits.
    private static final ThreadLocal<ArrayDeque<Runnable>> HOST_CALLS = new ThreadLocal<ArrayDeque<Runnable>>() {
        @Override protected ArrayDeque<Runnable> initialValue() { return new ArrayDeque<>(); }
    };
    private static final ThreadLocal<Boolean> DRAINING = new ThreadLocal<>();
    private static void afterUnlock(Runnable action) { HOST_CALLS.get().addLast(action); }
    private static void drainHostCalls() {
        if (Thread.holdsLock(LOCK) || Boolean.TRUE.equals(DRAINING.get())) return;
        DRAINING.set(Boolean.TRUE);
        try {
            Runnable action;
            while ((action=HOST_CALLS.get().pollFirst())!=null) {
                try { action.run(); } catch (Throwable ignored) { synchronized (LOCK) { errors++; } }
            }
        } finally { DRAINING.remove(); HOST_CALLS.remove(); }
    }
    private static final long DEADLINE_MS = 18_000L;
    private static final long ASR_TTL_MS = DEADLINE_MS;
    private static final int MAX_BUFFER_FRAMES = 32, MAX_BUFFER_CHARS = 32768;
    private static final int MAX_LISTENERS = 8;
    private static final IdentityHashMap<Object, Record> records = new IdentityHashMap<>();
    private static final ArrayDeque<Timing> timings = new ArrayDeque<>();
    private static final ThreadPoolExecutor workers = new ThreadPoolExecutor(0, 2, 15L, TimeUnit.SECONDS,
            new SynchronousQueue<Runnable>(), task -> {
                Thread thread = new Thread(task, "NX1-VoiceSemantic");
                thread.setDaemon(true); return thread;
            }, new ThreadPoolExecutor.AbortPolicy());
    private static Context context;
    private static boolean attempted;
    private static String installation = "not_installed";
    private static int hookCount;
    private static long generation, claimed, replies, transports, cancellations, deadlines, late, errors;
    private static String lastTrace = "", lastState = "";
    private static Object lastSent = JSONObject.NULL;
    private static Field parentField, dialogField, runningField, listenerField, configStoreField, currentConfigField;
    private static Method nlpMethod, linkMethod, completeMethod;
    private static long gateWindowAt, partialGateAt;
    private static int finalGateCount, partialGateCount;

    private VoiceSemantic() {}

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
                currentConfigField = field(manager, "G", config);
                linkMethod = method(configStore, "h", linkType);
                nlpMethod = method(listener, "onNlpResult", void.class, nlp);
                completeMethod = method(listener, "onResponseComplete", void.class);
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
                    ,completeMethod
                };
                String[] stages = {"asr", "nlp", "record_start", "error", "vad",
                                   "reset", "prepare", "stop", "destroy", "release", "payload", "complete"};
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
            VoiceTrace.reportExternal("installed".equals(installation) ? "semantic_hook_ready" : "semantic_hook_unavailable",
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
        try {
        synchronized (LOCK) {
            if (!"installed".equals(installation)) return;
            if ("payload".equals(stage)) {
                payload(p.args[1]);
            } else if ("asr".equals(stage)) {
                onAsr(p.thisObject, (String)p.args[0], (Boolean)p.args[1], (String)p.args[2]);
            } else if ("nlp".equals(stage)) {
                if (onNlp(p.thisObject, p.args[0])) p.setResult(null);
            } else if ("complete".equals(stage)) {
                if (onComplete(p.thisObject)) p.setResult(null);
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
                if ("record_start".equals(stage)) OfficialAskAiSelfTest.cancelForVoice();
                invalidateLocked(p.thisObject);
            }
        }
        } finally { drainHostCalls(); }
    }

    private static boolean onComplete(Object listener) throws Exception {
        Record record = records.get(listener);
        if (record == null) return false;
        if (Looper.myLooper() != record.looper || !recordCurrent(record)) {
            cancel(record); return false;
        }
        // The fieldless callback cannot grant a new intent. Only already-bound text can wait.
        if (record.completionState != 0) return true;
        Pending pending = record.pending;
        if (pending != null && current(pending) && !record.blocked && !pending.delivered
                && !pending.expired && SystemClock.elapsedRealtime() < pending.deadline) {
            record.completionState = 1;
            report(record, "semantic_completion_held");
            return true;
        }
        if (pending == null) report(record, "semantic_closed_without_nlp");
        if (pending != null && !pending.delivered) {
            // A deferred reply/restoration owns completion until its lock-free host call returns.
            record.completionState = 1;
            uncertainOrFallback(pending);
            return true;
        }
        else if (pending == null) cancelQuiet(record);
        record.completionState = 2;
        return false;
    }

    private static void releaseCompletion(Record record) {
        if (record.completionState != 1) return;
        record.completionState = 2; // Mark before original invocation; never retry a thrown callback.
        final long epoch=record.callbackEpoch;
        afterUnlock(() -> {
            try {
                synchronized (LOCK) {
                    if (epoch!=record.callbackEpoch || Looper.myLooper()!=record.looper || !recordCurrent(record)) return;
                }
                XposedBridge.invokeOriginalMethod(completeMethod, record.listener, new Object[0]);
                synchronized (LOCK) { report(record, "semantic_completion_released"); }
            } catch (Throwable ignored) { synchronized (LOCK) { errors++; } }
        });
    }

    private static void onAsr(Object listener, String asr, boolean finished, String sid) throws Exception {
        final GateEvent gate = beginGate(finished);
        try {
        Record previous = records.get(listener);
        if (previous != null && finished && previous.asr.equals(asr) && previous.sid.equals(sid)) {
            gateReport(gate, "semantic_gate_duplicate"); return;
        }
        if (previous != null) { cancel(previous); records.remove(listener); }
        if (!finished) { gateReport(gate, "semantic_gate_partial"); return; }
        if (sid == null || sid.trim().isEmpty() || sid.length() > 1024) { gateReport(gate, "semantic_gate_sid"); return; }
        if (Looper.myLooper() == null) { gateReport(gate, "semantic_gate_looper"); return; }
        try { VoiceIntent.validateAsr(asr); }
        catch (VoiceIntent.ParseException invalid) { gateReport(gate, "semantic_gate_input"); return; }
        OfficialAskAiBridge bridge = OfficialSemanticRuntime.bridge();
        Object manager = parentField.get(listener);
        String dialog = (String)dialogField.get(manager), link = link(manager);
        if (dialog == null || dialog.isEmpty() || dialog.length() > 1024) { gateReport(gate, "semantic_gate_dialog"); return; }
        if (link.isEmpty()) { gateReport(gate, "semantic_gate_link_unknown"); return; }
        gateReport(gate, "semantic_gate_link_" + link.toLowerCase(java.util.Locale.ROOT));
        if (!runningField.getBoolean(manager)) { gateReport(gate, "semantic_gate_inactive"); return; }
        if (listenerField.get(manager) != listener) { gateReport(gate, "semantic_gate_listener"); return; }
        if (records.size() >= MAX_LISTENERS) { gateReport(gate, "semantic_gate_capacity"); return; }
        gateReport(gate, "semantic_gate_accepted");
        final Record record = new Record(listener, manager, ++generation, asr, sid, dialog, link, Looper.myLooper());
        record.inferId = WechatVoiceClient.requestId(sid, dialog, "asr", asr);
        record.timing=new Timing(record.asrAt,record.inferId.substring(3,19));
        if(timings.size()==8)timings.removeFirst();timings.addLast(record.timing);
        report(record, "semantic_asr_ready");
        final OfficialAskAiBridge.CurrentConfig currentConfig = bridge==null?null:bridge.snapshotVoiceConfig(currentConfigField.get(manager));
        records.put(listener, record);
        record.inferTimeout = () -> {
            try {
            synchronized (LOCK) {
                if (records.get(listener) == record && !record.classificationDone && !record.blocked) {
                    report(record, "semantic_model_timeout"); fallback(record);
                }
            }
            } finally { drainHostCalls(); }
        };
        if (!record.handler.postDelayed(record.inferTimeout, 8000L)) { records.remove(listener); return; }
        record.cleanup = () -> {
            try {
            synchronized (LOCK) {
                if (records.get(listener) != record) return;
                if (record.pending != null && !record.pending.delivered) {
                    record.cleanupRequested=true;
                    fallback(record);
                    if(record.fallbackQueued) return;
                    afterUnlock(() -> {synchronized(LOCK) {
                        if(records.get(listener)==record) {cancelQuiet(record);records.remove(listener);}
                    }});
                    return;
                }
                cancelQuiet(record); records.remove(listener);
            }
            } finally { drainHostCalls(); }
        };
        if (!record.handler.postDelayed(record.cleanup, DEADLINE_MS + 2000L)) { records.remove(listener); return; }
        try {
            workers.execute(() -> {
            JSONObject snapshot=null;
            long contextAt=SystemClock.elapsedRealtime();
            try {
                JSONObject loaded=WechatVoiceClient.conversationContext(context, Math.min(record.asrAt+8000L,SystemClock.elapsedRealtime()+2000L));
                if(loaded!=null)snapshot=loaded.optJSONObject("context");
            } catch(Exception ignored) { }
            record.timing.contextMs=Math.max(0,SystemClock.elapsedRealtime()-contextAt);
            TypedIntent navigation=localNavigation(asr,snapshot);
            if(navigation!=null) {
                synchronized(LOCK) {
                    if(records.get(listener)!=record || record.blocked || record.classificationDone
                            || SystemClock.elapsedRealtime()>=record.asrAt+8000L)return;
                    record.conversationContext=snapshot;record.conversationRevision=snapshot.optLong("revision",-1);
                    record.timing.route="local_navigation";record.timing.model="not_run";record.timing.classifierMs=0;
                    if(!record.handler.post(() -> classifiedLocal(record,navigation))) {cancel(record);records.remove(listener);}
                }
                return;
            }
            OfficialAskAiBridge.Metadata prepared=bridge==null?null:bridge.prepareVoiceMetadata(currentConfig);
            synchronized(LOCK) {
            if(records.get(listener)!=record || record.blocked || record.classificationDone
                    || SystemClock.elapsedRealtime()>=record.asrAt+8000L)return;
            record.conversationContext=snapshot;
            record.conversationRevision=snapshot==null?-1:snapshot.optLong("revision",-1);
            record.timing.route="model";
            try {
            if(bridge==null) {
                record.timing.model="not_ready";
                report(record,"semantic_model_not_ready");
                if(!record.handler.post(() -> {try{synchronized(LOCK){classificationFailed(record);}}finally{drainHostCalls();}}))cancel(record);
                return;
            }
            JSONObject routing=classificationContext(snapshot);
            record.timing.model="running";record.timing.classifierAt=SystemClock.elapsedRealtime();
            record.inference = bridge.inferPrepared(asr, record.inferId, record.asrAt + 8000L,
                    routing==null?null:routing.toString(), prepared, result -> {
                record.timing.classifierMs=Math.max(0,SystemClock.elapsedRealtime()-record.timing.classifierAt);
                record.timing.model=result!=null&&result.errorCode==null?"complete":"error";
                if (!record.handler.post(() -> classified(record, result))) {
                    synchronized (LOCK) {
                        cancel(record);
                        if (records.get(listener) == record) records.remove(listener);
                    }
                }
            });
            } catch (RuntimeException failure) {
                record.timing.model="error";
                if (!record.handler.post(() -> {
                    try { synchronized (LOCK) { classificationFailed(record); } }
                    finally { drainHostCalls(); }
                })) {
                    cancel(record);
                    if (records.get(listener)==record) records.remove(listener);
                }
            }
            }
            });
        } catch (RuntimeException failure) { classificationFailed(record); }
        } catch (Exception | LinkageError error) {
            gateReport(gate, "semantic_gate_exception");
            throw error;
        }
    }

    /** Exact navigation only; missing/stale/ambiguous context always returns to the semantic model. */
    static TypedIntent localNavigation(String raw,JSONObject snapshot) {
        try {
            if(raw==null || raw.length()>24 || snapshot==null)return null;
            Object revision=snapshot.opt("revision"),scope=snapshot.opt("account_scope");
            if(!(revision instanceof Integer) && !(revision instanceof Long) || ((Number)revision).longValue()<0
                    || !(scope instanceof String) || !((String)scope).startsWith("stickos.wechat.")
                    || !((String)scope).matches("[A-Za-z0-9._-]{1,128}"))return null;
            JSONObject route=classificationContext(snapshot);
            String stage=route.optString("stage"),text=raw.trim().replaceAll("[。！？!?]+$","").trim();
            if(!stage.matches("CANDIDATES|CANCELLED|RECIPIENT_PENDING|SELECTED|SUGGESTIONS|DICTATING|DRAFT|SUBMITTED|SENT|NOT_SENT|UNCONFIRMED"))return null;
            String action=null;int selected=0;
            if(text.equals("重复")||text.equals("重复一遍")||text.equals("再说一遍"))action="wechat_repeat";
            JSONObject page=route.optJSONObject("pagination");
            boolean list=(stage.equals("CANDIDATES")||stage.equals("CANCELLED"))
                    && !route.optBoolean("has_selected") && !route.optBoolean("has_draft") && !route.optBoolean("has_pending_recipient");
            if(list && page!=null && text.matches("(?:下一页|下一批|后面一页|继续查|还有谁|(?:翻到|翻|转到|切到|切换到|回到|回去|返回)(?:下一页))"))action="wechat_next_page";
            if(list && page!=null && text.matches("(?:上一页|上一批|前一页|前面一页|(?:翻到|翻|转到|切到|切换到|回到|回去|返回)(?:上一页|前一页))"))action="wechat_previous_page";
            java.util.regex.Matcher number=java.util.regex.Pattern.compile("^(?:选择|选)?(?:第)?([1-9][0-9]{0,2}|[一二两三四五六七八九十百零]{1,5})(?:个|位|条)?$").matcher(text);
            if(action==null && number.matches()) {
                String literal=number.group(1).replace('两','二');
                if(literal.matches("[1-9][0-9]{0,2}"))selected=Integer.parseInt(literal);
                else for(int i=1;i<=300;i++)if(chineseNumber(i).equals(literal)){selected=i;break;}
                boolean suggestion=stage.equals("SUGGESTIONS") && route.optBoolean("has_selected") && route.optBoolean("has_suggestions") && selected>=1 && selected<=3;
                boolean contactList=(stage.equals("CANDIDATES")||stage.equals("RECIPIENT_PENDING")||stage.equals("CANCELLED"))
                        && !route.optBoolean("has_selected") && route.optBoolean("has_pending_recipient") && page==null;
                boolean contactShown=false;
                JSONArray shownNumbers=route.optJSONArray("candidate_numbers");
                if(contactList && shownNumbers!=null)for(int i=0;i<shownNumbers.length();i++)
                    if(selected==shownNumbers.optInt(i,-1)){contactShown=true;break;}
                boolean shown=selected>=1 && selected<=300 && (contactShown || list && page!=null && selected<=page.optInt("shown_count",0));
                if(!suggestion && !shown)return null;
                action="wechat_select";
            }
            if(action==null)return null;
            return VoiceIntent.parse(raw,new JSONObject().put("action",action)
                    .put("number","wechat_select".equals(action)?selected:null).toString());
        } catch(Exception invalid) {return null;}
    }
    private static String chineseNumber(int number) {
        String digits="零一二三四五六七八九";String out="";int rest=number;
        if(rest>=100){out=""+digits.charAt(rest/100)+"百";rest%=100;if(rest>0&&rest<10)out+="零";}
        if(rest>=10){if(rest>=20||number>=100)out+=digits.charAt(rest/10);out+="十";rest%=10;}
        if(rest>0)out+=digits.charAt(rest);return out;
    }
    private static void classifiedLocal(Record record,TypedIntent intent) {
        try {synchronized(LOCK) {
            try {
                if(!recordCurrent(record)||record.blocked||record.completionState==2||Looper.myLooper()!=record.looper
                        ||SystemClock.elapsedRealtime()>=record.asrAt+8000L)return;
                if(!VoiceIntent.validateAsr(record.asr).equals(intent.asrSha256))return;
                record.intent=intent;record.classificationDone=true;record.timing.classifiedAt=SystemClock.elapsedRealtime();
                if(record.inferTimeout!=null)record.handler.removeCallbacks(record.inferTimeout);
                if(record.pending!=null)maybeExecute(record.pending);
            }catch(Exception invalid){classificationFailed(record);}
        }} finally {drainHostCalls();}
    }

    /** Routing sees fixed state only. Messages, names, drafts and model suggestions are not routing instructions. */
    static JSONObject classificationContext(JSONObject snapshot) {
        if (snapshot==null) return null;
        String stage=snapshot.optString("stage", "EMPTY");
        if (!stage.matches("EMPTY|CANDIDATES|RECIPIENT_PENDING|SELECTED|SUGGESTIONS|DICTATING|DRAFT|SUBMITTED|SENT|NOT_SENT|UNCONFIRMED|CANCELLED|EXPIRED")) stage="EMPTY";
        Object candidates=snapshot.opt("candidates"),suggestions=snapshot.opt("suggestions");
        int count=candidates instanceof JSONArray?Math.min(3,((JSONArray)candidates).length()):0;
        JSONArray numbers=new JSONArray();
        try {
            int previous=0;
            for(int i=0;i<count;i++) {
                JSONObject row=((JSONArray)candidates).optJSONObject(i);
                Object rawNumber=row==null?null:row.opt("number");
                if(!(rawNumber instanceof Integer) && !(rawNumber instanceof Long)) continue;
                long number=((Number)rawNumber).longValue();
                if(number<=previous || number>300)continue;
                numbers.put(number);previous=(int)number;
            }
            JSONObject out=new JSONObject().put("stage",stage).put("candidate_count",numbers.length()).put("candidate_numbers",numbers)
                    .put("has_selected",snapshot.opt("selected") instanceof JSONObject)
                    .put("has_draft",snapshot.opt("draft") instanceof String && !((String)snapshot.opt("draft")).isEmpty())
                    .put("has_suggestions",suggestions instanceof JSONArray && ((JSONArray)suggestions).length()==2)
                    .put("has_pending_recipient",snapshot.opt("recipient_query") instanceof String && !((String)snapshot.opt("recipient_query")).isEmpty());
            JSONObject page=snapshot.optJSONObject("pagination");
            if(page!=null && ("recent".equals(page.opt("mode")) || "pending".equals(page.opt("mode")))
                    && page.opt("has_more") instanceof Boolean && page.opt("scan_complete") instanceof Boolean) {
                String[] fields={"shown_count","page_start","page_end"};
                long[] values=new long[3];boolean valid=true;
                for(int i=0;i<fields.length;i++) {
                    Object value=page.opt(fields[i]);
                    if(!(value instanceof Integer) && !(value instanceof Long)) {valid=false;break;}
                    values[i]=((Number)value).longValue();
                    if(values[i]<0 || values[i]>300)valid=false;
                }
                if(valid && values[1]<=values[2] && values[2]<=values[0]
                        && (values[1]==0?values[2]==0:values[2]-values[1]<3)) {
                    JSONObject sanitizedPage=new JSONObject().put("mode",page.opt("mode"))
                            .put("has_more",page.opt("has_more")).put("scan_complete",page.opt("scan_complete"))
                            .put("shown_count",values[0]).put("page_start",values[1]).put("page_end",values[2]);
                    Object previousPage=page.opt("has_previous"),number=page.opt("page_number"),loaded=page.opt("loaded_pages");
                    if(previousPage instanceof Boolean && (number instanceof Integer || number instanceof Long)
                            && (loaded instanceof Integer || loaded instanceof Long)) {
                        long n=((Number)number).longValue(),l=((Number)loaded).longValue();
                        if(n>=0 && n<=300 && l>=0 && l<=300 && l<=values[0] && n<=l && (n==0)==(l==0)
                                && ((Boolean)previousPage).booleanValue()==(n>1))
                            sanitizedPage.put("has_previous",previousPage).put("page_number",n).put("loaded_pages",l);
                    }
                    out.put("pagination",sanitizedPage);
                }
            }
            return out;
        } catch (Exception invalid) { throw new IllegalArgumentException("invalid_routing_context"); }
    }

    /** Runs on the original callback looper so buffered original frames can be restored immediately. */
    private static void classificationFailed(Record record) {
        if (records.get(record.listener)!=record || record.blocked || record.classificationDone) return;
        record.classificationDone=true;
        if (record.inferTimeout!=null) record.handler.removeCallbacks(record.inferTimeout);
        report(record,"semantic_model_bridge_failure");
        fallback(record);
    }

    // Gate diagnostics are a separate random observation stream, not private ASR/SID hashes.
    // Independent budgets ensure a stream of partial callbacks cannot consume final diagnostics.
    private static GateEvent beginGate(boolean finished) {
        long now = SystemClock.elapsedRealtime();
        if (now < gateWindowAt || now - gateWindowAt >= 60_000L) {
            gateWindowAt = now; finalGateCount = 0; partialGateCount = 0;
        }
        if (finished) {
            if (finalGateCount >= 16) return null;
            finalGateCount++;
        } else {
            if (partialGateCount >= 4 || partialGateCount > 0 && now - partialGateAt < 2000L) return null;
            partialGateCount++; partialGateAt = now;
        }
        GateEvent event = new GateEvent();
        gateReport(event, "semantic_gate_entered");
        return event;
    }
    private static void gateReport(GateEvent event, String phase) {
        if (event != null) VoiceTrace.reportExternal(phase, event.id, ++event.sequence);
    }
    private static final class GateEvent {
        final String id = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        int sequence;
    }

    private static void classified(Record record, OfficialAskAiBridge.Result result) {
        try {
        synchronized (LOCK) {
            try {
                if (!recordCurrent(record) || record.blocked || record.completionState == 2 || Looper.myLooper() != record.looper) return;
                if (SystemClock.elapsedRealtime() >= record.asrAt + 8000L) {
                    report(record, "semantic_model_timeout"); fallback(record); return;
                }
                record.classificationDone = true;
                record.timing.classifiedAt=SystemClock.elapsedRealtime();
                if (record.inferTimeout != null) record.handler.removeCallbacks(record.inferTimeout);
                if (result == null || !record.inferId.equals(result.requestId) || result.errorCode != null
                        || result.intent == null || !VoiceIntent.validateAsr(record.asr).equals(result.intent.asrSha256)) {
                    String code = result == null ? "" : result.errorCode;
                    String phase = "semantic_model_rejected";
                    switch (code == null ? "" : code) {
                        case "deadline": phase = "semantic_model_timeout"; break;
                        case "host_not_ready": case "host_replaced":
                        case "server_config_unavailable": case "model_config_unavailable": case "busy":
                            phase = "semantic_model_not_ready"; break;
                        case "create_failed": case "init_failed": case "start_failed": case "start_rejected":
                            phase = "semantic_model_start_failed"; break;
                        case "native_error": phase = "semantic_model_native_error"; break;
                        case "invalid_asr": case "invalid_intent": case "invalid_json":
                        case "invalid_json_constant": case "duplicate_json_key":
                        case "invalid_model_encoding": case "invalid_source_span":
                        case "model_output_too_large": case "overlapping_source_spans":
                        case "invalid_text": case "response_limit":
                        case "response_identity_invalid": case "response_identity_changed":
                        case "text_after_complete": case "unknown_event":
                            phase = "semantic_model_invalid_output"; break;
                        case "unexpected_model_action": case "nlp_present": case "nlp_command_present":
                        case "tool_info_present": case "event_tool_call": case "event_client_action": case "event_unspecified":
                            phase = "semantic_model_action_rejected"; break;
                        case "bridge_failure": case "worker_unavailable": case "cleanup_unconfirmed":
                        case "invalid_callback": case "fingerprint_unavailable":
                            phase = "semantic_model_bridge_failure"; break;
                        case "incomplete_response": case "cancelled":
                            phase = "semantic_model_incomplete"; break;
                        default: break;
                    }
                    if (result != null && record.inferId.equals(result.requestId) && result.nativeCode != null) {
                        issue(record,phase,"");
                        VoiceTrace.reportNativeError(phase, record.inferId.substring(3,19), ++record.reportSequence,
                                result.nativeCode, result.cloudCode, result.errorStage);
                    } else if ("semantic_model_action_rejected".equals(phase)) {
                        issue(record,phase,"");
                        VoiceTrace.reportFailure(phase, record.inferId.substring(3,19), ++record.reportSequence,
                                ProbeFailureCodes.normalize(result.errorCode));
                    } else report(record, phase);
                    fallback(record); return;
                }
                report(record, "semantic_model_ready");
                if (!supported(result.intent)) { fallback(record); return; }
                record.intent = result.intent;
                if (record.pending != null) maybeExecute(record.pending);
            } catch (Throwable ignored) { errors++; fallback(record); }
        }
        } finally { drainHostCalls(); }
    }

    private static boolean supported(TypedIntent intent) {
        return VoiceIntent.WECHAT_STATUS.equals(intent.action) || VoiceIntent.SCHOOL_NEXT_CLASS.equals(intent.action)
                || VoiceIntent.WECHAT_SEND.equals(intent.action) || VoiceIntent.CLARIFY.equals(intent.action)
                || VoiceIntent.isConversation(intent);
    }

    private static boolean onNlp(Object listener, Object original) throws Exception {
        Record record = records.get(listener);
        if (record == null || original == null || record.blocked && (record.pending == null || !record.pending.suppressOriginal)) return false;
        Pending pending = record.pending;
        if (!recordCurrent(record) || Looper.myLooper() != record.looper) {
            cancel(record); records.remove(listener); return false;
        }
        String sid = string(original, "getSessionId"), query = string(original, "getQuery");
        int round = ((Integer)read(original, "getRound")).intValue();
        String nlpDialog = string(original, "getDialogId");
        boolean same = record.sid.equals(sid) && (record.asr.equals(query) || pending != null && query.trim().isEmpty())
                && (nlpDialog.isEmpty() || record.dialog.equals(nlpDialog));
        if (record.sid.equals(sid) && !nlpDialog.isEmpty() && !record.dialog.equals(nlpDialog) && !record.dialogMismatchReported) {
            record.dialogMismatchReported = true;
            report(record, "semantic_nlp_dialog_mismatch");
        }
        if (read(original, "getCommand") != null) {
            // Keep original local actions. If same-round text was held, restore it before this command.
            if (pending != null && same && pending.round == round && pending.nlpDialog.equals(nlpDialog)) fallback(record);
            else cancel(record);
            record.blocked = true;
            if(!record.fallbackQueued)records.remove(listener);
            return false;
        }
        if (pending != null && (!same || pending.round != round || !pending.nlpDialog.equals(nlpDialog))) {
            cancel(record); record.blocked = true; records.remove(listener); return false;
        }
        if (!same) return false;
        if(record.timing.firstNlpAt<0)record.timing.firstNlpAt=SystemClock.elapsedRealtime();
        // Keep a bounded delivered tombstone so late original text cannot replace our final.
        // Commands and different contexts passed the checks above and are never swallowed.
        if (pending != null && pending.suppressOriginal) return true;
        if (record.completionState == 2) return pending != null && pending.delivered;
        if (pending == null && string(original, "getAnswer").isEmpty() && string(original, "getSpoken").isEmpty()) return false;
        if (SystemClock.elapsedRealtime() >= record.asrAt + DEADLINE_MS) {
            boolean submitted = pending != null && isSend(pending) && pending.executionStarted;
            if (pending != null) uncertainOrFallback(pending); else fallback(record);
            return submitted || pending != null && (pending.delivered || pending.delivering || pending.suppressOriginal);
        }
        if (pending != null && pending.delivered) return true;
        if (pending == null) {
            String id = WechatVoiceClient.requestId(record.sid, record.dialog, round, record.asr);
            Object template = copy(original, "");
            pending = new Pending(record, round, nlpDialog, id, template);
            record.pending = pending; claimed++; lastTrace = pending.trace; lastState = "classifying"; lastSent = JSONObject.NULL;
            record.timing.executionTag=pending.id.substring(3,19);
            report(pending, "semantic_claimed");
            final Pending owned = pending;
            pending.timeout = () -> timeout(owned);
            if (!pending.handler.postDelayed(pending.timeout, Math.max(1L, pending.deadline - SystemClock.elapsedRealtime()))) {
                cancelQuiet(record); return false;
            }
        }
        try {
            Object frame = snapshot(original);
            int size = frameChars(frame);
            if (pending.frames.size() >= MAX_BUFFER_FRAMES || size > MAX_BUFFER_CHARS - pending.bufferChars) {
                boolean submitted = isSend(pending) && pending.executionStarted;
                uncertainOrFallback(pending); return submitted || pending.delivered || pending.delivering || pending.suppressOriginal;
            }
            pending.frames.add(frame); pending.bufferChars += size;
        } catch (Exception invalidFrame) {
            boolean submitted = isSend(pending) && pending.executionStarted;
            uncertainOrFallback(pending); return submitted || pending.delivered || pending.delivering || pending.suppressOriginal;
        }
        maybeExecute(pending);
        return true;
    }

    private static void maybeExecute(Pending pending) {
        if (!current(pending) || pending.record.blocked || pending.executionQueued || !pending.record.classificationDone) return;
        if (pending.record.intent == null || !supported(pending.record.intent)) { fallback(pending.record); return; }
        pending.executionQueued = true;
        try { workers.execute(() -> execute(pending)); }
        catch (RejectedExecutionException busy) { fallback(pending.record); }
    }

    private static void execute(Pending pending) {
        synchronized (LOCK) {
            if (!current(pending) || pending.record.blocked || SystemClock.elapsedRealtime() >= pending.deadline) {
                dropped(pending); return;
            }
            pending.executionStarted = true;
            pending.record.timing.executorAt=SystemClock.elapsedRealtime();
            report(pending, "semantic_executor_started");
        }
        JSONObject result = null;
        try {
            Record record = pending.record;
            result = VoiceIntentExecutor.execute(context, record.sid, record.dialog, pending.round,
                    record.asr, record.intent, record.conversationRevision, pending.deadline-1200L,new VoiceIntentExecutor.Guard() {
                        public boolean active() { synchronized(LOCK) {
                            return current(pending) && !record.blocked && !pending.delivered && SystemClock.elapsedRealtime()<pending.deadline;
                        }}
                        public void model(OfficialAskAiBridge.Handle handle) { synchronized(LOCK) {
                            record.timing.followupModelRequested=true;
                            if(!active())handle.cancel();else record.followupInference=handle;
                        }}
                    });
        } catch (Throwable ignored) { }
        finally {pending.record.timing.executorMs=Math.max(0,SystemClock.elapsedRealtime()-pending.record.timing.executorAt);}
        final JSONObject response = result;
        if (!pending.handler.post(() -> finish(pending, response))) {
            synchronized (LOCK) { fail(pending); }
        }
    }

    private static void timeout(Pending pending) {
        try {
        synchronized (LOCK) {
            if (!current(pending)) {
                if (!isSend(pending) && !pending.localFailureReply || !pending.delivered && !pending.suppressOriginal) forgetOwned(pending);
                return;
            }
            if (pending.delivered) { cancelQuiet(pending.record); records.remove(pending.record.listener); return; }
            deadlines++; pending.expired = true; report(pending, "semantic_deadline");
            uncertainOrFallback(pending);
        }
        } finally { drainHostCalls(); }
    }

    private static void finish(Pending pending, JSONObject result) {
        try {
        synchronized (LOCK) {
            if (!current(pending)) { dropped(pending); if (!pending.delivered && !pending.suppressOriginal) forgetOwned(pending); return; }
            if (pending.delivered || pending.delivering || Looper.myLooper() != pending.record.looper) { dropped(pending); return; }
            if (pending.expired || SystemClock.elapsedRealtime() >= pending.deadline) { uncertainOrFallback(pending); return; }
            try {
                if (result == null || !pending.id.equals(result.opt("idempotencyKey"))) { uncertainOrFallback(pending); return; }
                Object sent = result.opt("sent");
                String text = result.optString("display_text", ""), state = result.optString("state", "");
                if (text.isEmpty() || text.length() > 160 || !state.matches("[a-z_]{1,64}")
                        || !(sent instanceof Boolean) && sent != JSONObject.NULL || !isSend(pending) && sent != JSONObject.NULL
                        || "sent".equals(state) && !Boolean.TRUE.equals(sent)
                        || Boolean.TRUE.equals(sent) && (!"sent".equals(state)
                        || !result.optString("chatId", "").matches("[A-Za-z0-9_][A-Za-z0-9_@.-]{0,255}")
                        || result.optString("chatId", "").endsWith("@chatroom")
                        || !result.optString("approvalId", "").matches("[A-Za-z0-9_-]{24}"))) { uncertainOrFallback(pending); return; }
                if (!pending.id.equals(WechatVoiceClient.requestId(pending.record.sid, pending.record.dialog, pending.round, pending.record.asr))) {
                    uncertainOrFallback(pending); return;
                }
                render(pending,text,state,sent);
            } catch (Throwable ignored) { errors++; uncertainOrFallback(pending); }
        }
        } finally { drainHostCalls(); }
    }

    private static boolean isSend(Pending pending) {
        return pending.record.intent != null && (VoiceIntent.WECHAT_SEND.equals(pending.record.intent.action)
                || "wechat_send_draft".equals(pending.record.intent.action));
    }
    private static void uncertainOrFallback(Pending pending) {
        if (!pending.executionStarted) { fallback(pending.record); return; }
        if (!isSend(pending)) {
            boolean timedOut = pending.expired || SystemClock.elapsedRealtime() >= pending.deadline-1200L;
            String subject = VoiceIntent.SCHOOL_NEXT_CLASS.equals(pending.record.intent.action) ? "课表查询"
                    : pending.record.intent.action.startsWith("wechat_") ? "微信查询" : "这次请求";
            pending.localFailureReply = true;
            render(pending,subject+(timedOut ? "超时" : "未完成")+"，可稍后重试。",
                    timedOut ? "query_timeout" : "query_incomplete",JSONObject.NULL);
            return;
        }
        // The extension may already have submitted the message. No execute retry or false failure.
        JSONObject unknown=WechatVoiceClient.unconfirmed(pending.id);
        render(pending,unknown.optString("display_text", ""),"unconfirmed",JSONObject.NULL);
    }
    private static void render(Pending pending,String text,String state,Object sent) {
        if (!current(pending) || pending.delivered || pending.delivering || Looper.myLooper()!=pending.record.looper) {
            dropped(pending); return;
        }
        try {
            issue(pending.record,state,text);
            pending.resultRecorded = true; lastState = state; lastSent = sent; report(pending, "semantic_result_ready");
            final Object reply = copy(pending.template, text);
            final long epoch=pending.record.callbackEpoch;
            pending.replyText = text; pending.delivering = true;
            afterUnlock(() -> {
                synchronized (LOCK) {
                    if(epoch!=pending.record.callbackEpoch || !current(pending) || pending.record.blocked
                            || Looper.myLooper()!=pending.record.looper) {pending.delivering=false;dropped(pending);return;}
                }
                boolean failed=false;
                long renderAt=SystemClock.elapsedRealtime();
                try {
                XposedBridge.invokeOriginalMethod(nlpMethod, pending.record.listener, new Object[]{reply});
                } catch(Throwable ignored) {failed=true;}
                finally {pending.record.timing.renderMs=Math.max(0,SystemClock.elapsedRealtime()-renderAt);}
                synchronized (LOCK) {
                    pending.delivering = false;
                    if (!current(pending) || epoch!=pending.record.callbackEpoch) { dropped(pending); forgetOwned(pending); return; }
                    if(failed) {errors++;fallback(pending.record);return;}
                    if (!pending.renderReported) { fallback(pending.record); return; }
                    pending.delivered = true; pending.frames.clear(); pending.bufferChars = 0; replies++;
                    endTiming(pending.record,state);
                    report(pending, "semantic_reply_returned");
                    releaseCompletion(pending.record);
                }
            });
        } catch (Throwable ignored) { pending.delivering = false; errors++; fallback(pending.record); }
    }

    private static void fallback(Record record) {
        if(record.fallbackQueued)return;
        Pending pending = record.pending;
        if (record.inference != null) record.inference.cancel();
        if (record.followupInference != null) record.followupInference.cancel();
        record.blocked = true;
        if (pending == null) { releaseCompletion(record); return; }
        if (pending.timeout != null) pending.handler.removeCallbacks(pending.timeout);
        if ((isSend(pending) && pending.executionStarted || pending.localFailureReply) && !pending.delivered) {
            // A renderer failure cannot turn a submitted send or a local error into the old refusal.
            // Do not recursively render here. Retain only a bounded same-context suppression tombstone.
            if (!pending.resultRecorded) { lastState = "unconfirmed"; lastSent = JSONObject.NULL; }
            pending.suppressOriginal = true; pending.frames.clear(); pending.bufferChars = 0;
            if (record.inferTimeout != null) record.handler.removeCallbacks(record.inferTimeout);
            releaseCompletion(record);
            pending.cancelled = true;
            report(pending, "semantic_failed");
            endTiming(record,"render_failed");
            return;
        }
        final ArrayList<Object> frames=pending.delivered?new ArrayList<>():new ArrayList<>(pending.frames);
        final long epoch=record.callbackEpoch;
        record.fallbackQueued=true;
        pending.frames.clear(); pending.bufferChars = 0;
        afterUnlock(() -> {
            try {
                for(Object frame:frames) {
                    synchronized (LOCK) {
                        if(epoch!=record.callbackEpoch || !current(pending) || Looper.myLooper()!=record.looper)return;
                    }
                    XposedBridge.invokeOriginalMethod(nlpMethod, record.listener, new Object[]{frame});
                }
            } catch(Throwable ignored) {synchronized (LOCK) {errors++;}}
            finally {
                synchronized (LOCK) {
                    record.fallbackQueued=false;
                    if(epoch==record.callbackEpoch && records.get(record.listener)==record) {
                        report(pending,"semantic_original_restored");
                        endTiming(record,"original_restored");
                        releaseCompletion(record);
                        // Completion was queued first. Its call runs before terminal record cleanup.
                        afterUnlock(() -> {
                            synchronized (LOCK) {
                                if(epoch!=record.callbackEpoch || records.get(record.listener)!=record)return;
                                cancelQuiet(record);
                                if(record.cleanupRequested)records.remove(record.listener);
                            }
                        });
                    }
                }
            }
        });
    }

    private static Object snapshot(Object original) throws Exception {
        Class<?> type = original.getClass(); Object clone = type.getDeclaredConstructor().newInstance();
        for (String suffix : new String[]{"Sub", "DialogId", "SessionId", "Domain", "Intent", "Round", "Query",
                "Answer", "Spoken", "Finished", "HasNextRound", "RawData", "Offline", "Command"}) {
            Method getter = type.getMethod("get" + suffix);
            type.getMethod("set" + suffix, getter.getReturnType()).invoke(clone, getter.invoke(original));
        }
        return clone;
    }
    private static int frameChars(Object frame) throws Exception {
        int size = 0;
        for (String suffix : new String[]{"Sub", "DialogId", "SessionId", "Domain", "Intent", "Query", "Answer", "Spoken", "RawData"}) {
            String text = string(frame, "get" + suffix);
            if (text.length() > MAX_BUFFER_CHARS - size) return MAX_BUFFER_CHARS + 1;
            size += text.length();
        }
        return size;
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
                report(pending, "semantic_render_called");
                return; // Entry into x1.r is not a Bluetooth/lens acknowledgement.
            }
        }
    }
    private static String link(Object manager) throws Exception {
        Object result = linkMethod.invoke(configStoreField.get(manager));
        if (!(result instanceof Enum<?>)) return "";
        String name = ((Enum<?>)result).name();
        // 554 wake linkType 3 selects RAYCLAW. Its Java completion sends 0x0C;
        // a held callback is released only after a bound reply/fallback, never for a new round.
        return "AUTO".equals(name) || "ALI".equals(name) || "RAYNEO".equals(name) || "RAYCLAW".equals(name) ? name : "";
    }
    private static boolean current(Pending pending) {
        try {
            return !pending.cancelled && pending.record.completionState != 2 && pending.record.pending == pending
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
        endTiming(record,"cancelled");
        // Lifecycle changes discard a held old callback instead of closing a later session.
        if (record.completionState == 1) record.completionState = 2;
        if (record.inference != null) record.inference.cancel();
        if (record.followupInference != null) record.followupInference.cancel();
        if (record.inferTimeout != null) record.handler.removeCallbacks(record.inferTimeout);
        Pending pending = record.pending;
        if (pending != null) {
            pending.frames.clear(); pending.bufferChars = 0;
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
        record.callbackEpoch++;
        Pending pending = record.pending;
        if (pending != null && !pending.cancelled && !pending.delivered) {
            cancellations++; report(pending, "semantic_cancelled");
        }
        cancelQuiet(record);
    }
    private static void dropped(Pending pending) {
        if (!pending.lateReported) { pending.lateReported = true; late++; report(pending, "semantic_late_dropped"); }
    }
    private static void fail(Pending pending) {
        errors++; report(pending, "semantic_failed");
        cancelQuiet(pending.record);
        if (records.get(pending.record.listener) == pending.record) records.remove(pending.record.listener);
    }
    private static void report(Pending pending, String phase) {
        report(pending.record, phase);
    }
    private static void report(Record record, String phase) {
        issue(record,phase,record.pending==null?"":record.pending.replyText);
        VoiceTrace.reportExternal(phase, record.inferId.substring(3,19), ++record.reportSequence);
    }
    private static void issue(Record record,String code,String display) {
        if(!VoiceIssueLog.failure(code))return;
        try {VoiceIssueLog.record(context,record.inferId.substring(3,19),code,record.asr,display,record.timing.status());}
        catch(Throwable ignored) { }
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
                JSONArray recent=new JSONArray();for(Timing timing:timings)recent.put(timing.status());
                out.put("installation", installation).put("implementation_version",34).put("hooks", hookCount).put("pending", pending)
                        .put("claimed", claimed).put("reply_returned", replies).put("transport_entries", transports)
                        .put("completion_policy", "hold_bound_once").put("mode", "typed_send")
                        .put("display_cancelled", cancellations).put("deadline", deadlines).put("late_dropped", late)
                        .put("errors", errors).put("workers_active", workers.getActiveCount())
                        .put("last_trace", lastTrace).put("last_result_state", lastState).put("last_result_sent", lastSent)
                        .put("glasses_confirmation", "unobserved").put("timing_clock","elapsed_realtime_ms").put("recent_timings",recent);
            } catch (Exception ignored) { }
            return out;
        }
    }

    private static void endTiming(Record record,String outcome) {
        if(record.timing.totalMs<0){record.timing.totalMs=Math.max(0,SystemClock.elapsedRealtime()-record.asrAt);record.timing.outcome=outcome;}
    }
    private static final class Timing {
        final long start;final String turn;
        volatile long contextMs=-1,classifierAt=-1,classifierMs=-1,classifiedAt=-1,firstNlpAt=-1,executorAt=-1,executorMs=-1,renderMs=-1,totalMs=-1;
        volatile String route="pending",model="not_run",outcome="pending";
        volatile String executionTag="";
        volatile boolean followupModelRequested;
        Timing(long start,String turn){this.start=start;this.turn=turn;}
        private Object value(long n){return n<0?JSONObject.NULL:n;}
        JSONObject status()throws Exception {
            return new JSONObject().put("inference_tag",turn).put("execution_tag",executionTag.isEmpty()?JSONObject.NULL:executionTag)
                    .put("route",route).put("intent_classifier_state",model).put("outcome",outcome)
                    .put("followup_model_requested",followupModelRequested)
                    .put("context_ms",value(contextMs)).put("classifier_ms",value(classifierMs))
                    .put("first_nlp_ms",value(firstNlpAt<0?-1:Math.max(0,firstNlpAt-start)))
                    .put("nlp_wait_ms",value(firstNlpAt<0||classifiedAt<0?-1:Math.max(0,firstNlpAt-classifiedAt)))
                    .put("executor_ms",value(executorMs)).put("render_ms",value(renderMs)).put("total_ms",value(totalMs));
        }
    }
    private static final class Record {
        final Object listener, manager;
        final long generation, asrAt;
        final String asr, sid, dialog, link;
        final Looper looper;
        final Handler handler;
        Runnable cleanup, inferTimeout;
        Pending pending;
        OfficialAskAiBridge.Handle inference;
        OfficialAskAiBridge.Handle followupInference;
        String inferId;
        TypedIntent intent;
        JSONObject conversationContext;
        Timing timing;
        long conversationRevision=-1;
        boolean classificationDone, blocked, dialogMismatchReported;
        boolean fallbackQueued, cleanupRequested;
        long callbackEpoch;
        int reportSequence, completionState; // 0 unobserved, 1 held, 2 closed/discarded
        Record(Object listener, Object manager, long generation, String asr, String sid, String dialog, String link, Looper looper) {
            this.listener=listener; this.manager=manager; this.generation=generation; this.asr=asr;
            this.sid=sid; this.dialog=dialog; this.link=link; this.looper=looper; this.handler=new Handler(looper);
            this.asrAt=SystemClock.elapsedRealtime();this.timing=new Timing(asrAt,"");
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
        final ArrayList<Object> frames = new ArrayList<>();
        int bufferChars;
        boolean executionQueued, executionStarted, delivering, delivered, cancelled, expired, lateReported, renderReported,
                resultRecorded, suppressOriginal, localFailureReply;
        Pending(Record record, int round, String nlpDialog, String id, Object template) {
            this.record=record; this.generation=record.generation; this.round=round; this.nlpDialog=nlpDialog;
            this.id=id; this.trace=record.inferId.substring(3,19); this.template=template;
            this.deadline=record.asrAt+DEADLINE_MS; this.handler=new Handler(record.looper);
        }
    }
}
