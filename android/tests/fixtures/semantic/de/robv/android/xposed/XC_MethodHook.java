// Synthetic test API shape, independently implemented for local tests only.
package de.robv.android.xposed;
public class XC_MethodHook {
 protected void beforeHookedMethod(MethodHookParam p)throws Throwable{}
 protected void afterHookedMethod(MethodHookParam p)throws Throwable{}
 public static class MethodHookParam {public Object thisObject;public Object[] args;public boolean returnEarly;
 private Object result;public void setResult(Object v){result=v;returnEarly=true;}public Object getResult(){return result;}}
 public class Unhook {private java.lang.reflect.Member member;Unhook(java.lang.reflect.Member m){member=m;}
 public void unhook(){XposedBridge.hooks.remove(member);}}
}