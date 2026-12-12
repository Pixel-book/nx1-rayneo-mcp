package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.os.SystemClock;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.regex.Pattern;

/** Verified-build candidate. No initialization, login, token export or tool execution.
 * Native CLIENT_ACTION can have upstream/native effects; offline tests do not prove a
 * read-only cloud mode. Do not wire live until that boundary has been resolved.
 */
public final class OfficialAskAiBridge {
    private static final String API = "com.rayneo.airuntime.controller.";
    private static final Pattern ID = Pattern.compile("vx-[0-9a-f]{64}");
    private static final AtomicBoolean OCCUPIED = new AtomicBoolean();
    private static final ExecutorService CACHE_WRITER = Executors.newSingleThreadExecutor(r -> {
        Thread t=new Thread(r,"NX1-AskAI-template-store"); t.setDaemon(true); return t;
    });
    private static final ScheduledExecutorService TIMER = Executors.newSingleThreadScheduledExecutor(
        new ThreadFactory() { public Thread newThread(Runnable r) {
            Thread t = new Thread(r, "NX1-AskAI-deadline"); t.setDaemon(true); return t;
        }});
    private final Object plugin;
    private final OfficialIdentity.Layout layout;
    private final ClassLoader loader;
    private final OfficialModelTemplateCache cache;
    private OfficialModelTemplateCache.Template observedTemplate;
    private long metadataRevision;
    private volatile Metadata metadata;
    private volatile boolean retired;
    private volatile Handle active;

    public interface Callback { void onResult(Result result); }
    public static final class Result {
        public final String requestId;
        public final TypedIntent intent;
        public final String errorCode;
        public final Integer nativeCode;
        public final String cloudCode;
        public final String errorStage;
        private Result(String id, TypedIntent value, String error, Integer nativeValue, String cloudValue, String stage) {
            requestId = id; intent = value; errorCode = error;
            nativeCode = nativeValue; cloudCode = cloudValue; errorStage = stage;
        }
    }
    static final class ConfigMetadata {
        final String userName, deviceName, deviceModel, environment;
        ConfigMetadata(String u, String n, String m, String e) { userName = u; deviceName = n; deviceModel = m; environment=e; }
    }
    static final class CurrentConfig {
        final ConfigMetadata config;
        final String language, appVersion, glassesVersion;
        CurrentConfig(ConfigMetadata c,String l,String a,String g) { config=c; language=l; appVersion=a; glassesVersion=g; }
    }
    static final class Metadata {
        final ConfigMetadata config;
        final String model, language, locale, timeZone, region, appVersion, glassesVersion;
        Metadata(ConfigMetadata c, String[] p) {
            config = c; model = p[0]; language = p[1]; locale = p[2]; timeZone = p[3];
            region = p[4]; appVersion = p[5]; glassesVersion = p[6];
        }
    }

    OfficialAskAiBridge(Object originalPlugin, OfficialIdentity.Layout hostLayout, Context host) {
        if (hostLayout == null || hostLayout != OfficialIdentity.forVersion(hostLayout.version)
                || originalPlugin == null || !hostLayout.plugin.equals(originalPlugin.getClass().getName()))
            throw new IllegalArgumentException("wrong_host_type");
        plugin = originalPlugin;
        layout = hostLayout;
        loader = plugin.getClass().getClassLoader();
        cache = new OfficialModelTemplateCache(host,layout.version);
    }

    /** Snapshot only fixed metadata; no original object, text, session or billing ID is retained. */
    public void observeTemplates(Object config, Object params) {
        acceptMetadata(snapshotParams(snapshotConfig(config), params));
    }
    ConfigMetadata snapshotConfig(Object config) {
        originalType(config, "RayNeoAskAIConfig");
        return new ConfigMetadata(metadataString(config, "UserName"), metadataString(config, "DeviceName"), metadataString(config, "DeviceModel"), environment(config));
    }
    Metadata snapshotParams(ConfigMetadata config, Object params) {
        originalType(params, "RayNeoAskAIParams");
        if (config == null) throw new IllegalArgumentException("missing_config_metadata");
        String[] names = {"Model", "LanguageCode", "Locale", "TimeZone", "Region", "AppVersion", "GlassesVersion"};
        String[] values = new String[names.length];
        for (int i = 0; i < names.length; i++) values[i] = metadataString(params, names[i]);
        if (values[0] == null || values[0].trim().isEmpty()) throw new IllegalArgumentException("model_config_unavailable");
        return new Metadata(config, values);
    }
    synchronized boolean acceptMetadata(Metadata value) {
        if (retired || value == null) return false;
        metadata = value; metadataRevision++;
        try { observedTemplate = template(value); }
        catch (IllegalArgumentException invalid) { observedTemplate = null; }
        return true;
    }
    /** Only MetadataObserver.completed calls this after original init/start and cleanup checks. */
    synchronized boolean acceptObservedMetadata(Metadata value) {
        if (!acceptMetadata(value)) return false;
        final OfficialModelTemplateCache.Template snapshot=observedTemplate;
        final long revision=metadataRevision;
        try { if (snapshot!=null) CACHE_WRITER.execute(() -> {
            synchronized(OfficialAskAiBridge.this) {
                if (retired || metadataRevision!=revision) return;
            }
            cache.save(snapshot);
        }); } catch (RuntimeException failure) { cache.note("save_failed"); }
        return true;
    }
    private OfficialModelTemplateCache.Template template(Metadata value) {
        return new OfficialModelTemplateCache.Template(layout.version,value.config.environment,
                new String[]{value.model,value.language,value.locale,value.timeZone,value.region});
    }
    /** Reflection only: called on the original ASR looper, with no preferences or network access. */
    CurrentConfig snapshotVoiceConfig(Object config) {
        try {
            originalType(config,"RayNeoAiConfig");
            ConfigMetadata identity=new ConfigMetadata(metadataString(config,"UserName"),metadataString(config,"DeviceName"),
                    metadataString(config,"DeviceModel"),environment(config));
            String language=metadataString(config,"LanguageCode"), app=metadataString(config,"AppVersion"), glasses=metadataString(config,"GlassesVersion");
            for (String required:new String[]{identity.userName,identity.deviceName,identity.deviceModel,identity.environment,language,app,glasses})
                if (required==null || required.trim().isEmpty()) throw new IllegalArgumentException("current_config_unavailable");
            return new CurrentConfig(identity,language,app,glasses);
        } catch (RuntimeException invalid) { cache.note("current_config_unavailable"); return null; }
    }
    private String environment(Object config) {
        try {
            return serverEnvironment(call(config,"getServerConfig"));
        } catch (ReflectiveOperationException | RuntimeException unavailable) { return null; }
    }
    private String serverEnvironment(Object server) throws ReflectiveOperationException {
        originalType(server,"RayNeoServerConfig");
        Object value=call(server,"getEnvironment"); originalType(value,"RayNeoServerEnvironment");
        return value instanceof Enum<?> ? ((Enum<?>)value).name() : null;
    }
    /** Private worker only. A newer original observation always wins over an in-flight disk read. */
    Metadata prepareVoiceMetadata(CurrentConfig current) {
        final long revision;
        OfficialModelTemplateCache.Template template;
        synchronized(this) {
            if (retired) { cache.note("retired"); return null; }
            revision=metadataRevision; template=observedTemplate;
        }
        if (current==null) { cache.note("current_config_unavailable"); return null; }
        boolean disk=template==null || !template.environment.equals(current.config.environment);
        if (disk) template=cache.load(current.config.environment);
        synchronized(this) {
            if (retired) { cache.note("retired"); return null; }
            if (metadataRevision!=revision) { template=observedTemplate; disk=false; }
            if (template==null || !template.environment.equals(current.config.environment)) return null;
            Metadata value=new Metadata(current.config,new String[]{template.values[0],current.language,template.values[2],
                    template.values[3],template.values[4],current.appVersion,current.glassesVersion});
            observedTemplate=template;
            cache.note(disk?"restored":"warm");
            return value;
        }
    }
    org.json.JSONObject cacheStatus() { return cache.status(); }
    public boolean hasMetadata() { return !retired && metadata != null; }
    private void originalType(Object value, String name) {
        if (value == null || !value.getClass().getName().equals(API + name) || value.getClass().getClassLoader() != loader)
            throw new IllegalArgumentException("wrong_template_type");
    }
    private static String metadataString(Object object, String name) {
        try {
            Object raw = call(object, "get" + name);
            if (raw == null) return null;
            if (!(raw instanceof String)) throw new IllegalArgumentException("invalid_metadata");
            String value = (String) raw;
            if (value.length() > 512) throw new IllegalArgumentException("invalid_metadata");
            for (int i = 0; i < value.length(); i++) {
                char c = value.charAt(i);
                if (Character.isISOControl(c)) throw new IllegalArgumentException("invalid_metadata");
                if (Character.isHighSurrogate(c)) {
                    if (++i == value.length() || !Character.isLowSurrogate(value.charAt(i))) throw new IllegalArgumentException("invalid_metadata");
                } else if (Character.isLowSurrogate(c)) throw new IllegalArgumentException("invalid_metadata");
            }
            return value;
        } catch (ReflectiveOperationException failure) { throw new IllegalArgumentException("invalid_metadata"); }
    }

    /** A replacement original plugin invalidates the old bridge without reinitializing AIRuntime. */
    synchronized void retire() {
        retired = true;
        metadata = null;
        observedTemplate = null;
        metadataRevision++;
        Handle current = active;
        if (current != null) current.cancel();
    }

    /** Nonblocking. Callback runs on the private worker/deadline thread, never native_cb.
     * Caller must guard the original voice round before displaying/executing an intent.
     * A deadline/cancellation result does not release the global slot until cleanup exits.
     */
    public Handle infer(String rawAsr, String requestId, long deadlineElapsed, Callback callback) {
        return infer(rawAsr,requestId,deadlineElapsed,null,callback);
    }
    public Handle infer(String rawAsr,String requestId,long deadlineElapsed,String conversationContext,Callback callback) {
        return inferWithMode(rawAsr,requestId,deadlineElapsed,conversationContext,0,callback);
    }
    Handle inferPrepared(String rawAsr,String requestId,long deadlineElapsed,String conversationContext,Metadata prepared,Callback callback) {
        return inferWithMode(rawAsr,requestId,deadlineElapsed,conversationContext,0,callback,prepared);
    }
    public Handle inferReplyOptions(String rawAsr,String requestId,long deadlineElapsed,String conversationContext,Callback callback) {
        return inferWithMode(rawAsr,requestId,deadlineElapsed,conversationContext,1,callback);
    }
    public Handle inferRevision(String rawAsr,String requestId,long deadlineElapsed,String conversationContext,Callback callback) {
        return inferWithMode(rawAsr,requestId,deadlineElapsed,conversationContext,2,callback);
    }
    private Handle inferWithMode(String rawAsr,String requestId,long deadlineElapsed,String conversationContext,int mode,Callback callback) {
        return inferWithMode(rawAsr,requestId,deadlineElapsed,conversationContext,mode,callback,metadata);
    }
    private Handle inferWithMode(String rawAsr,String requestId,long deadlineElapsed,String conversationContext,int mode,Callback callback,Metadata source) {
        if (callback == null) throw new IllegalArgumentException("missing_callback");
        final Handle h = new Handle(rawAsr, requestId, deadlineElapsed, callback, source);
        String error = retired ? "host_replaced" : null;
        if (requestId == null || !ID.matcher(requestId).matches()) error = "invalid_request_id";
        long remaining = deadlineElapsed - SystemClock.elapsedRealtime();
        if (error == null && (remaining < 1 || remaining > 8000)) error = "invalid_deadline";
        try { if (error == null) h.prompt = mode==1 ? VoiceIntent.replyPrompt(rawAsr,conversationContext)
                : mode==2 ? VoiceIntent.revisePrompt(rawAsr,conversationContext) : VoiceIntent.prompt(rawAsr,conversationContext); }
        catch (VoiceIntent.ParseException e) { error = e.code; }
        if (error == null && h.source == null) error = "model_config_unavailable";
        if (error == null && !OCCUPIED.compareAndSet(false, true)) error = "busy";
        if (error != null) {
            final String fixedError = error;
            TIMER.execute(new Runnable() { public void run() { h.finish(null, fixedError); }});
            return h;
        }
        h.ownsSlot = true;
        // Publish per-turn identity only after the caller's lifecycle guard and an acquired inference slot.
        // A cancelled/expired worker or a busy request must not replace an active round's follow-up source.
        synchronized (this) { if (!retired) metadata=source; }
        active = h;
        h.timeout = TIMER.schedule(new Runnable() {
            public void run() { h.finish(null, "deadline"); }
        }, Math.max(0, deadlineElapsed - SystemClock.elapsedRealtime()), TimeUnit.MILLISECONDS);
        Thread worker = new Thread(new Runnable() { public void run() { h.runOwned(); }},
            "NX1-AskAI-owned");
        worker.setDaemon(true);
        try { worker.start(); }
        catch (RuntimeException e) { h.finish(null, "worker_unavailable"); OCCUPIED.set(false); }
        return h;
    }

    public final class Handle {
        private final String asr, id;
        private final long deadline;
        private final Callback callback;
        private final Metadata source;
        private final AtomicBoolean closed = new AtomicBoolean();
        private final CountDownLatch changed = new CountDownLatch(1);
        private final StringBuilder text = new StringBuilder();
        private volatile ScheduledFuture<?> timeout;
        private volatile boolean ownsSlot;
        private volatile String prompt;
        private Object controller, task;
        private String taskName;
        private String dialog = "", round = "", failure;
        private Integer nativeCode;
        private String cloudCode, failureStage;
        private volatile String sdkStage;
        private volatile boolean completeEvent;
        private boolean responseComplete, startAttempted;
        private int eventCount;
        Handle(String a, String i, long d, Callback c, Metadata s) {
            asr = a; id = i; deadline = d; callback = c; source = s;
        }
        public void cancel() {
            TIMER.execute(new Runnable() { public void run() { finish(null, "cancelled"); }});
        }
        private boolean alive() { return !closed.get() && SystemClock.elapsedRealtime() < deadline; }
        private synchronized void requireAlive() throws BridgeFailure {
            if (retired) throw new BridgeFailure("host_replaced");
            if (!alive()) throw new BridgeFailure("deadline");
            if (failure != null) throw new BridgeFailure(failure);
        }
        private void finish(TypedIntent intent, String error) {
            if (!closed.compareAndSet(false, true)) return;
            ScheduledFuture<?> scheduled = timeout;
            if (scheduled != null) scheduled.cancel(false);
            changed.countDown();
            final Result result;
            synchronized (this) {
                result = new Result(id, intent, error, error == null ? null : nativeCode,
                    error == null ? null : cloudCode, error == null ? null : failureStage != null ? failureStage : sdkStage);
            }
            Thread delivery = new Thread(new Runnable() { public void run() {
                try { callback.onResult(result); }
                catch (RuntimeException ignored) { /* Callback content is never logged. */ }
            }}, "NX1-AskAI-result");
            delivery.setDaemon(true);
            delivery.start();
        }
        private void runOwned() {
            TypedIntent completedIntent = null;
            try {
                requireAlive();
                Field stored = plugin.getClass().getDeclaredField(layout.storeField); stored.setAccessible(true);
                Object store = stored.get(plugin);
                if (store == null || !store.getClass().getName().equals(layout.configStore))
                    throw new BridgeFailure("server_config_unavailable");
                Object serverConfig = call(store, "a");
                if (serverConfig == null || serverConfig.getClass() != type("RayNeoServerConfig"))
                    throw new BridgeFailure("server_config_unavailable");
                if (source.config.environment != null && !source.config.environment.equals(serverEnvironment(serverConfig)))
                    throw new BridgeFailure("server_config_unavailable");
                Object config = type("RayNeoAskAIConfig").getConstructor().newInstance();
                set(config, "ServerConfig", type("RayNeoServerConfig"), serverConfig);
                set(config, "UserName", String.class, source.config.userName);
                set(config, "DeviceName", String.class, source.config.deviceName);
                set(config, "DeviceModel", String.class, source.config.deviceModel);
                set(config, "Timeout", long.class, Math.max(1L, deadline - SystemClock.elapsedRealtime()));
                Object params = type("RayNeoAskAIParams").getConstructor().newInstance();
                String[] names = {"Model", "LanguageCode", "Locale", "TimeZone", "Region", "AppVersion", "GlassesVersion"};
                String[] values = {source.model, source.language, source.locale, source.timeZone, source.region, source.appVersion, source.glassesVersion};
                for (int i = 0; i < names.length; i++) set(params, names[i], String.class, values[i]);
                set(params, "BillingRequestId", String.class, UUID.randomUUID().toString().replace("-", ""));
                // Empty official default dialog: a fresh model context, never the voice SID/dialog.
                // Model is captured from an original request, never invented or left empty.
                set(params, "Text", String.class, prompt);
                set(params, "SelectedSkillKeys", java.util.List.class, new ArrayList<String>());
                Object generation = type("RayNeoAskAIGenerationOptions").getConstructor().newInstance();
                set(generation, "EnableReasoning", boolean.class, false);
                set(generation, "EnableWebSearch", boolean.class, false);
                set(params, "GenerationOptions", type("RayNeoAskAIGenerationOptions"), generation);
                Object references = type("RayNeoAskAIReferConfig").getConstructor().newInstance();
                set(params, "ReferConfig", type("RayNeoAskAIReferConfig"), references);
                requireAlive();
                controller = type("AskAIController").getConstructor().newInstance();
                // A namespace separate from the original plugin's ask_ai_<requestId> tasks.
                taskName = "nx1_intent_" + id + "_" + UUID.randomUUID().toString();
                task = controller.getClass().getMethod("createTask", String.class).invoke(controller, taskName);
                if (task == null || task.getClass() != type("AskAITask")) throw new BridgeFailure("create_failed");
                requireAlive();
                Class<?> listenerType = type("AskAIResultListener");
                Object listener = Proxy.newProxyInstance(loader, new Class<?>[] {listenerType}, (p, m, args) -> {
                    if (m.getDeclaringClass() == Object.class) {
                        if (m.getName().equals("hashCode")) return System.identityHashCode(p);
                        if (m.getName().equals("equals")) return p == args[0];
                        return "NX1AskAIListener";
                    }
                    onCallback(m.getName(), args);
                    return null;
                });
                sdkStage = "init";
                Object initialized = task.getClass().getMethod("initTask", type("RayNeoAskAIConfig"), listenerType)
                    .invoke(task, config, listener);
                requireAlive(); // Preserve an error callback emitted before initTask returns false.
                if (!Boolean.TRUE.equals(initialized)) throw new BridgeFailure("init_failed");
                requireAlive();
                startAttempted = true;
                sdkStage = "start";
                Object started = task.getClass().getMethod("startTask", type("RayNeoAskAIParams")).invoke(task, params);
                requireAlive(); // Preserve the first native error over a later false return.
                if (!Boolean.TRUE.equals(started)) throw new BridgeFailure("start_failed");
                sdkStage = "response";
                requireAlive();
                changed.await(Math.max(1L, deadline - SystemClock.elapsedRealtime()), TimeUnit.MILLISECONDS);
                if (closed.get()) return;
                requireAlive();
                String modelJson;
                synchronized (this) {
                    if (failure != null) throw new BridgeFailure(failure);
                    if (!completeEvent || !responseComplete) throw new BridgeFailure("incomplete_response");
                    modelJson = text.toString();
                }
                completedIntent = VoiceIntent.parse(asr, modelJson);
                requireAlive();
            } catch (BridgeFailure e) { finish(null, e.code); }
              catch (VoiceIntent.ParseException e) { finish(null, e.code); }
              catch (InterruptedException e) { Thread.currentThread().interrupt(); finish(null, "cancelled"); }
              catch (ReflectiveOperationException | RuntimeException | LinkageError e) { finish(null, "bridge_failure"); }
            finally {
                // Cleanup runs only on the owning worker, never concurrently with init/start/native_cb.
                try {
                    if (task != null && startAttempted && !completeEvent) call(task, "stopTask");
                } catch (ReflectiveOperationException | RuntimeException | LinkageError ignored) { }
                boolean destroyed = controller == null || taskName == null;
                try {
                    if (controller != null && taskName != null) {
                        controller.getClass().getMethod("destroyTask", String.class).invoke(controller, taskName);
                        destroyed = true;
                    }
                } catch (ReflectiveOperationException | RuntimeException | LinkageError ignored) { }
                prompt = null;
                synchronized (this) { text.setLength(0); }
                // A native destroy exception leaves ownership unknown: keep the slot latched.
                if (ownsSlot && destroyed) OCCUPIED.set(false);
                if (active == this) active = null;
                if (!destroyed) finish(null, "cleanup_unconfirmed");
                else if (completedIntent != null) {
                    synchronized (this) {
                        if (failure != null) finish(null, failure);
                        else if (retired) finish(null, "host_replaced");
                        else if (alive()) finish(completedIntent, null);
                        else finish(null, "deadline");
                    }
                }
            }
        }
        private synchronized void fail(String code) {
            if (!alive()) return;
            if (failure == null) { failure = code; failureStage = sdkStage; }
            changed.countDown();
        }
        private synchronized void onCallback(String name, Object[] args) {
            if (!alive() || failure != null) return;
            try {
                if (++eventCount > 256) { fail("response_limit"); return; }
                if (name.equals("onError")) {
                    if (args == null || args.length != 2 || !(args[0] instanceof Integer) || !(args[1] instanceof String)) {
                        fail("invalid_callback"); return;
                    }
                    nativeCode = (Integer) args[0];
                    cloudCode = cloudCode(nativeCode.intValue(), (String) args[1]);
                    fail("native_error"); return;
                }
                if (name.equals("onStartResult")) {
                    if (args == null || args.length != 2 || !(args[0] instanceof Boolean) || !(args[1] instanceof String)) {
                        fail("invalid_callback"); return;
                    }
                    if (!Boolean.TRUE.equals(args[0])) { fail("start_rejected"); failureStage = "start"; }
                    return;
                }
                if (name.equals("onResponseComplete")) {
                    responseComplete = true;
                    if (!completeEvent) fail("incomplete_response");
                    else changed.countDown();
                    return;
                }
                if (!name.equals("onAskAiResponse") || args == null || args.length != 1
                        || args[0] == null || args[0].getClass() != type("RayNeoAskAIResponse")) {
                    fail("invalid_callback"); return;
                }
                Object response = args[0];
                sdkStage = "response";
                String nextDialog = (String) call(response, "getDialogId");
                String nextRound = (String) call(response, "getRoundId");
                if (nextDialog == null || nextRound == null || nextDialog.length() > 256 || nextRound.length() > 256) {
                    fail("response_identity_invalid"); return;
                }
                if ((!dialog.isEmpty() && !dialog.equals(nextDialog)) || (!round.isEmpty() && !round.equals(nextRound))) {
                    fail("response_identity_changed"); return;
                }
                if (!nextDialog.isEmpty()) dialog = nextDialog;
                if (!nextRound.isEmpty()) round = nextRound;
                Object event = call(response, "getEventType");
                if (!(event instanceof Enum)) { fail("unknown_event"); return; }
                String kind = ((Enum<?>) event).name();
                if (kind.equals("CLIENT_ACTION")) { fail("event_client_action"); return; }
                Object nlp = call(response, "getNlp");
                if (nlp != null && call(nlp, "getCommand") != null) {
                    fail("nlp_command_present"); return;
                }
                // Original Flutter treats TOOL_CALL/ToolCallInfo as display-only progress.
                // No progress is forwarded to an original listener or a tool executor.
                if (kind.equals("TOOL_CALL")) return;
                if (kind.equals("TEXT_DELTA")) {
                    String part = (String) call(response, "getText");
                    if (part == null) { fail("invalid_text"); return; }
                    if (completeEvent) { fail("text_after_complete"); return; }
                    if (text.length() + part.length() > 8192) { fail("response_limit"); return; }
                    text.append(part);
                } else if (kind.equals("REASONING_DELTA")) {
                    // Never add reasoning text to the executable intent.
                } else if (kind.equals("FINISHED") || kind.equals("COMPLETED")) {
                    // Match the original accumulator: terminal text is not part of the answer.
                    if (kind.equals("COMPLETED")) {
                        if (!Boolean.TRUE.equals(call(response, "getFinished"))) { fail("incomplete_response"); return; }
                        completeEvent = true;
                    }
                } else fail(kind.equals("UNSPECIFIED") ? "event_unspecified" : "unknown_event");
            } catch (ReflectiveOperationException | RuntimeException | LinkageError e) { fail("invalid_callback"); }
        }
    }
    /** Only verified native error wrappers' bounded code is retained; their descriptions are never stored. */
    private static String cloudCode(int nativeCode, String message) {
        final String prefix, delimiter;
        if (nativeCode == 8001) { prefix = "RayClaw Error :"; delimiter = " message: "; }
        else if (nativeCode == 1009) { prefix = "Service Error: "; delimiter = ": "; }
        else return null;
        if (message == null || !message.startsWith(prefix)) return null;
        String head = message.substring(0, Math.min(message.length(), prefix.length() + 64 + delimiter.length()));
        int split = head.indexOf(delimiter, prefix.length());
        if (nativeCode == 1009 && split < 0 && message.length() <= prefix.length() + 64) split = message.length();
        if (split < prefix.length() + 1 || split > prefix.length() + 64) return null;
        String code = head.substring(prefix.length(), split);
        return code.matches("[A-Za-z0-9_.:-]{1,64}") ? code : null;
    }
    private Class<?> type(String name) throws ClassNotFoundException {
        return Class.forName(API + name, false, loader);
    }
    private static Object call(Object object, String method) throws ReflectiveOperationException {
        return object.getClass().getMethod(method).invoke(object);
    }
    private static void set(Object object, String suffix, Class<?> argType, Object value)
            throws ReflectiveOperationException {
        object.getClass().getMethod("set" + suffix, argType).invoke(object, value);
    }
    private static final class BridgeFailure extends Exception {
        final String code;
        BridgeFailure(String value) { super(value); code = value; }
    }
}
