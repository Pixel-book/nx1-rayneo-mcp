package io.seagull.nx1.rayneobridge;

import android.content.Context;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.UUID;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Captures the host and observes its own initialization; never invokes global SDK initialization. */
public final class OfficialSemanticRuntime {
    private static final Object LOCK = new Object();
    private static boolean attempted;
    private static String state = "not_installed";
    private static Object hostInstance;
    private static OfficialAskAiBridge current;
    private OfficialSemanticRuntime() { }

    public static void install(Context host, ClassLoader loader) {
        synchronized (LOCK) {
            if (attempted) return;
            attempted = true;
            ArrayList<XC_MethodHook.Unhook> installed = new ArrayList<>();
            boolean metadataHookReady = false;
            try {
                if (host == null || loader == null || !OfficialIdentity.HOST.equals(host.getPackageName())
                        || OfficialIdentity.verifiedUid(host) != android.os.Process.myUid()) {
                    state = "host_rejected"; return;
                }
                final OfficialIdentity.Layout layout = OfficialIdentity.layout(host);
                final Class<?> plugin = Class.forName(layout.plugin, false, loader);
                Class<?> settings = Class.forName("com.rayneo.rayneo_venus_sdk_plugin.b", false, loader);
                Method initialized = plugin.getDeclaredMethod("w", settings);
                if (initialized.getReturnType() != boolean.class) throw new NoSuchMethodException();
                Constructor<?>[] constructors = plugin.getDeclaredConstructors();
                if (constructors.length == 0) throw new IllegalStateException("missing_constructor");
                for (Constructor<?> constructor : constructors) {
                    installed.add(XposedBridge.hookMethod(constructor, new XC_MethodHook() {
                        @Override protected void afterHookedMethod(MethodHookParam param) {
                            try {
                                if (param.hasThrowable() || param.thisObject == null || param.thisObject.getClass() != plugin) return;
                                synchronized (LOCK) {
                                    if (hostInstance == param.thisObject) return;
                                    OfficialAskAiBridge replacement = new OfficialAskAiBridge(param.thisObject, layout, host);
                                    OfficialAskAiBridge previous = current;
                                    hostInstance = param.thisObject;
                                    current = replacement;
                                    state = "captured";
                                    if (previous != null) previous.retire();
                                    OfficialAskAiMetadataObserver.retire(previous);
                                }
                            } catch (RuntimeException | LinkageError error) {
                                synchronized (LOCK) { state = "capture_failed"; }
                            }
                        }
                    }));
                }
                installed.add(XposedBridge.hookMethod(initialized, new XC_MethodHook() {
                    @Override protected void afterHookedMethod(MethodHookParam param) {
                        if (param.hasThrowable()) return;
                        OfficialAskAiBridge owner;
                        synchronized (LOCK) { owner = param.thisObject == hostInstance ? current : null; }
                        // false can mean an unrelated subsystem failed; do not reintroduce the H gate.
                        if (owner != null) OfficialAskAiSelfTest.onRuntimeInitialized(host, owner);
                    }
                }));
                OfficialAskAiMetadataObserver.install(host, loader);
                metadataHookReady = true;
                state = "waiting_host";
            } catch (ReflectiveOperationException | RuntimeException | LinkageError error) {
                for (XC_MethodHook.Unhook hook : installed) {
                    try { hook.unhook(); } catch (RuntimeException | LinkageError ignored) { }
                }
                state = "hook_unavailable";
            } finally {
                VoiceTrace.reportExternal(metadataHookReady ? "semantic_metadata_hook_ready" : "semantic_metadata_hook_unavailable",
                        UUID.randomUUID().toString().replace("-", "").substring(0,16),0);
            }
        }
    }

    public static OfficialAskAiBridge bridge() { synchronized (LOCK) { return current; } }
    static OfficialAskAiBridge forHost(Object original) { synchronized (LOCK) { return original == hostInstance ? current : null; } }
    static boolean isIdle(OfficialAskAiBridge owner) {
        return owner != null && owner == bridge() && OfficialAskAiMetadataObserver.isIdle(owner);
    }
    /** captured describes an observed Java instance, not online/model-ready authorization. */
    public static String status() { synchronized (LOCK) { return state; } }
    public static org.json.JSONObject cacheStatus() {
        OfficialAskAiBridge owner=bridge();
        return owner==null?new org.json.JSONObject():owner.cacheStatus();
    }
}
