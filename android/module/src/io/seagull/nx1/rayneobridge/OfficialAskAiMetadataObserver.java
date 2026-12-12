package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.os.SystemClock;
import java.lang.ref.WeakReference;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.IdentityHashMap;
import java.util.Map;
import java.util.Iterator;
import java.util.UUID;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Original x.l-owned task metadata only. Never reads the request Map or changes SDK results. */
final class OfficialAskAiMetadataObserver {
    private static final Object LOCK = new Object();
    private static final String EXTRA = "nx1.askai.metadata.scope";
    private static final int MAX_TASKS = 8, MAX_DEPTH = 8;
    private static final long TTL = 120000L;
    private static final ThreadLocal<Scope> SCOPE = new ThreadLocal<>();
    private static final IdentityHashMap<Object, Pending> TASKS = new IdentityHashMap<>();
    private static final ScheduledThreadPoolExecutor TIMER = new ScheduledThreadPoolExecutor(1, r -> {
        Thread t = new Thread(r, "NX1-AskAI-metadata-expiry"); t.setDaemon(true); return t;
    });
    static { TIMER.setRemoveOnCancelPolicy(true); }
    private static final IdentityHashMap<Object, Boolean> UNCERTAIN = new IdentityHashMap<>();
    private static boolean installed, overflow, idleVerified;
    private static int scopes;
    private static OfficialAskAiBridge idleOwner;
    private static Field helperHost, helperController, helperTasks, controllerTasks, taskName, taskDestroyed, taskInit;
    private static Field recordTask, recordKey, recordEnded;
    private static Class<?> taskClass;
    private static Context context;
    private static final class Scope {
        final Scope previous;
        final Object helper, controller;
        final OfficialAskAiBridge owner;
        final int depth;
        Scope(Scope p, Object h, Object c, OfficialAskAiBridge o) {
            previous = p; helper = h; controller = c; owner = o; depth = p == null ? 1 : Math.min(MAX_DEPTH + 1, p.depth + 1);
        }
    }
    private static final class Pending {
        final Object task, helper, controller;
        final OfficialAskAiBridge owner;
        final OfficialAskAiBridge.ConfigMetadata config;
        final long created = SystemClock.elapsedRealtime();
        OfficialAskAiBridge.Metadata metadata;
        WeakReference<Object> record;
        ScheduledFuture<?> expiry;
        Pending(Object t, Scope s, OfficialAskAiBridge.ConfigMetadata c) {
            task = t; helper = s.helper; controller = s.controller; owner = s.owner; config = c;
        }
    }
    private OfficialAskAiMetadataObserver() { }
    static void install(Context host, ClassLoader loader) throws ReflectiveOperationException {
        ArrayList<XC_MethodHook.Unhook> hooks = new ArrayList<>();
        OfficialIdentity.Layout layout = OfficialIdentity.layout(host);
        Class<?> helper = Class.forName(layout.askHelper, false, loader);
        Class<?> record = Class.forName(layout.askRecord, false, loader);
        Class<?> controller = Class.forName("com.rayneo.airuntime.controller.AskAIController", false, loader);
        taskClass = Class.forName("com.rayneo.airuntime.controller.AskAITask", false, loader);
        Class<?> config = Class.forName("com.rayneo.airuntime.controller.RayNeoAskAIConfig", false, loader);
        Class<?> params = Class.forName("com.rayneo.airuntime.controller.RayNeoAskAIParams", false, loader);
        Class<?> listener = Class.forName("com.rayneo.airuntime.controller.AskAIResultListener", false, loader);
        helperHost = field(helper,"a"); helperController = field(helper,"d"); helperTasks = field(helper,"e");
        controllerTasks = field(controller,"taskMap"); taskName = field(taskClass,"name");
        taskDestroyed = field(taskClass,"destroyed"); taskInit = field(taskClass,"isInit");
        recordTask = field(record,"c"); recordKey = field(record,"a"); recordEnded = field(record,"e");
        Method original = method(helper,"l",boolean.class,Map.class);
        Method cleanup = method(helper,"i",void.class,record);
        Method init = method(taskClass,"initTask",boolean.class,config,listener);
        Method start = method(taskClass,"startTask",boolean.class,params);
        context = host;
        try {
            hooks.add(XposedBridge.hookMethod(original,new XC_MethodHook() {
                @Override protected void beforeHookedMethod(MethodHookParam p) {
                    Scope previous = SCOPE.get(); p.setObjectExtra(EXTRA, previous);
                    Scope next = new Scope(previous,null,null,null);
                    try {
                        OfficialAskAiBridge owner = OfficialSemanticRuntime.forHost(helperHost.get(p.thisObject));
                        if (owner != null && (previous == null || previous.depth < MAX_DEPTH)) {
                            next = new Scope(previous,p.thisObject,helperController.get(p.thisObject),owner);
                            synchronized (LOCK) { scopes++; idleVerified = false; }
                            OfficialAskAiSelfTest.cancelForOriginalRequest();
                        }
                    } catch (ReflectiveOperationException | RuntimeException ignored) { }
                    SCOPE.set(next);
                }
                @Override protected void afterHookedMethod(MethodHookParam p) {
                    Scope ended = SCOPE.get(); Scope previous = (Scope)p.getObjectExtra(EXTRA);
                    if (previous == null) SCOPE.remove(); else SCOPE.set(previous);
                    if (ended != null && ended.owner != null) {
                        synchronized (LOCK) { scopes--; if (p.hasThrowable()) markUncertain(ended.helper); }
                        maybeProbe(ended.owner);
                    }
                }
            }));
            hooks.add(XposedBridge.hookMethod(init,new XC_MethodHook() {
                @Override protected void afterHookedMethod(MethodHookParam p) {
                    try {
                        Scope s = ownedScope(p.thisObject);
                        if (s == null || p.hasThrowable() || !Boolean.TRUE.equals(p.getResult())) return;
                        Pending value = new Pending(p.thisObject,s,s.owner.snapshotConfig(p.args[0]));
                        synchronized (LOCK) {
                            if (TASKS.size() >= MAX_TASKS || TASKS.containsKey(p.thisObject)) { markUncertain(s.helper); return; }
                            TASKS.put(p.thisObject,value);
                        }
                        synchronized (LOCK) { value.expiry = TIMER.schedule(() -> expire(value),TTL,TimeUnit.MILLISECONDS); }
                    } catch (ReflectiveOperationException | RuntimeException ignored) { Scope s = SCOPE.get(); if (s != null && s.owner != null) markUncertain(s.helper); }
                }
            }));
            hooks.add(XposedBridge.hookMethod(start,new XC_MethodHook() {
                @Override protected void afterHookedMethod(MethodHookParam p) {
                    try {
                        Scope s = ownedScope(p.thisObject);
                        if (s == null) return;
                        synchronized (LOCK) {
                            Pending value = TASKS.get(p.thisObject);
                            if (value != null && value.owner == s.owner && value.helper == s.helper && value.metadata == null) {
                                Map<?,?> originals = (Map<?,?>)helperTasks.get(s.helper);
                                if (originals.size() > MAX_TASKS) { markUncertain(s.helper); return; }
                                Object found = null;
                                for (Object record:originals.values()) if (recordTask.get(record) == p.thisObject) {
                                    if (found != null) { markUncertain(s.helper); return; }
                                    found = record;
                                }
                                if (found == null || (value.record != null && value.record.get() != found)) { markUncertain(s.helper); return; }
                                value.record = new WeakReference<>(found);
                                if (!p.hasThrowable() && Boolean.TRUE.equals(p.getResult()))
                                    value.metadata = s.owner.snapshotParams(value.config,p.args[0]);
                            }
                        }
                    } catch (ReflectiveOperationException | RuntimeException ignored) { Scope s = SCOPE.get(); if (s != null && s.owner != null) markUncertain(s.helper); }
                }
            }));
            hooks.add(XposedBridge.hookMethod(cleanup,new XC_MethodHook() {
                @Override protected void afterHookedMethod(MethodHookParam p) { completed(p); }
            }));
            synchronized (LOCK) { installed = true; }
        } catch (RuntimeException | LinkageError failure) {
            for (XC_MethodHook.Unhook hook:hooks) try { hook.unhook(); } catch (RuntimeException ignored) { }
            throw failure;
        }
    }
    private static Scope ownedScope(Object task) throws ReflectiveOperationException {
        Scope s = SCOPE.get();
        if (s == null || s.owner == null || task == null || task.getClass() != taskClass) return null;
        if (OfficialSemanticRuntime.forHost(helperHost.get(s.helper)) != s.owner) return null;
        String name = (String) taskName.get(task);
        if (name == null || !name.startsWith("ask_ai_") || name.length() > 256) return null;
        if (((Map<?,?>)controllerTasks.get(s.controller)).get(name) != task) return null;
        return s;
    }
    private static void completed(XC_MethodHook.MethodHookParam p) {
        OfficialAskAiBridge owner = null;
        boolean ready = false;
        try {
            if (p.hasThrowable() || p.args == null || p.args.length != 1) return;
            Object record = p.args[0], task = recordTask.get(record);
            OfficialAskAiBridge current = OfficialSemanticRuntime.forHost(helperHost.get(p.thisObject));
            synchronized (LOCK) {
                Pending value = TASKS.get(task);
                if (value == null || value.helper != p.thisObject || value.owner != current || value.record == null || value.record.get() != record) return;
                Map<?,?> original = (Map<?,?>)helperTasks.get(p.thisObject);
                Map<?,?> nativeTasks = (Map<?,?>)controllerTasks.get(value.controller);
                if (!recordEnded.getBoolean(record) || original.get(recordKey.get(record)) == record
                        || !taskDestroyed.getBoolean(task) || taskInit.getBoolean(task) || nativeTasks.containsValue(task)) return;
                TASKS.remove(task);
                if (value.expiry != null) value.expiry.cancel(false);
                if (value.metadata != null && SystemClock.elapsedRealtime() - value.created <= TTL) {
                    ready = value.owner.acceptObservedMetadata(value.metadata);
                }
                owner = value.owner;
                idleOwner = owner; idleVerified = original.isEmpty();
                if (original.isEmpty() && nativeTasks.isEmpty()) {
                    Iterator<Pending> iterator = TASKS.values().iterator();
                    boolean clean = true;
                    while (iterator.hasNext()) {
                        Pending residual = iterator.next();
                        if (residual.helper != p.thisObject) continue;
                        if (!taskDestroyed.getBoolean(residual.task) || taskInit.getBoolean(residual.task)) { clean = false; continue; }
                        if (residual.expiry != null) residual.expiry.cancel(false);
                        iterator.remove();
                    }
                    if (clean) UNCERTAIN.remove(p.thisObject);
                }
            }
        } catch (ReflectiveOperationException | RuntimeException ignored) { markUncertain(p.thisObject); }
        if (ready) VoiceTrace.reportExternal("semantic_metadata_ready",UUID.randomUUID().toString().replace("-","").substring(0,16),0);
        if (owner != null) maybeProbe(owner);
    }
    private static void expire(Pending value) {
        synchronized (LOCK) {
            if (TASKS.get(value.task) == value) { TASKS.remove(value.task); markUncertain(value.helper); }
        }
    }
    private static void markUncertain(Object helper) {
        synchronized (LOCK) {
            if (helper == null || (UNCERTAIN.size() >= MAX_TASKS && !UNCERTAIN.containsKey(helper))) overflow = true;
            else UNCERTAIN.put(helper, Boolean.TRUE);
            idleVerified = false;
        }
    }
    static boolean isIdle(OfficialAskAiBridge owner) {
        synchronized (LOCK) { return installed && !overflow && UNCERTAIN.isEmpty() && idleVerified && idleOwner == owner && scopes == 0 && TASKS.isEmpty(); }
    }
    static void retire(OfficialAskAiBridge old) {
        synchronized (LOCK) {
            for (Pending value:TASKS.values()) if (value.expiry != null) value.expiry.cancel(false);
            TASKS.clear(); UNCERTAIN.clear(); overflow = false; idleVerified = false; idleOwner = null;
        }
    }
    private static void maybeProbe(OfficialAskAiBridge owner) {
        if (owner.hasMetadata() && isIdle(owner)) OfficialAskAiSelfTest.onMetadataReady(context,owner);
    }
    private static Field field(Class<?> type,String name) throws NoSuchFieldException {
        Field f = type.getDeclaredField(name); f.setAccessible(true); return f;
    }
    private static Method method(Class<?> type,String name,Class<?> result,Class<?>... args) throws NoSuchMethodException {
        Method m = type.getDeclaredMethod(name,args);
        if (m.getReturnType() != result) throw new NoSuchMethodException();
        m.setAccessible(true); return m;
    }
}
