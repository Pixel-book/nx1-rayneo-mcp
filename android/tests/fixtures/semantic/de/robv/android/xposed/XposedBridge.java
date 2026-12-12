// Synthetic test API shape, independently implemented for local tests only.
package de.robv.android.xposed;
import java.lang.reflect.*;import java.util.*;
public final class XposedBridge {
 public static final Map<Member,XC_MethodHook> hooks=new HashMap<>();public static int originalCalls;
 public static XC_MethodHook.Unhook hookMethod(Member m,XC_MethodHook hook){hooks.put(m,hook);return hook.new Unhook(m);}
 public static Object invokeOriginalMethod(Member m,Object target,Object[] args)throws Throwable {
 originalCalls++;try{return ((Method)m).invoke(target,args);}catch(InvocationTargetException e){throw e.getCause();}}
 public static XC_MethodHook.MethodHookParam dispatch(Object target,String name,Class<?>[] types,Object...args)throws Throwable {
 Method m=target.getClass().getDeclaredMethod(name,types);m.setAccessible(true);
 return dispatchMethod(m,target,args);}
 public static XC_MethodHook.MethodHookParam dispatchStatic(Class<?> owner,String name,Class<?>[] types,Object...args)throws Throwable {
 Method m=owner.getDeclaredMethod(name,types);m.setAccessible(true);return dispatchMethod(m,null,args);}
 private static XC_MethodHook.MethodHookParam dispatchMethod(Method m,Object target,Object[] args)throws Throwable {
 XC_MethodHook.MethodHookParam p=new XC_MethodHook.MethodHookParam();p.thisObject=target;p.args=args;
 XC_MethodHook hook=hooks.get(m);if(hook!=null)hook.beforeHookedMethod(p);
 if(!p.returnEarly)invokeOriginalMethod(m,target,p.args);if(hook!=null)hook.afterHookedMethod(p);return p;
 }
}