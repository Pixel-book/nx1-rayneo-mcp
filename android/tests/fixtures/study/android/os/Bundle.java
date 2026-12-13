package android.os;public class Bundle {private java.util.Map<String,Object>d=new java.util.HashMap<>();
public void putString(String k,String v){d.put(k,v);}public void putLong(String k,long v){d.put(k,v);}public void remove(String k){d.remove(k);}
public String getString(String k){return(String)d.get(k);}public long getLong(String k){return(Long)d.get(k);}public Object get(String k){return d.get(k);}
public boolean isEmpty(){return d.isEmpty();}public java.util.Set<String>keySet(){return d.keySet();}}