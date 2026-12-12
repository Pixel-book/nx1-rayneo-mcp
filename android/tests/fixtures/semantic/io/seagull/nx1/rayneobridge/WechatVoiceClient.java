// Synthetic test fixture; no vendor implementation or live account data.
package io.seagull.nx1.rayneobridge;import org.json.JSONObject;
final class WechatVoiceClient {static String requestId(String s,String d,String r,String a){return "vx-"+String.format("%064x",(s+d+r+a).hashCode()&0xffffffffL);}
 static volatile JSONObject snapshot;static volatile int contextCalls;
 static String requestId(String s,String d,int r,String a){return requestId(s,d,Integer.toString(r),a);}
 static JSONObject conversationContext(android.content.Context c,long d){contextCalls++;android.os.SystemClock.time+=17;return snapshot==null?null:new JSONObject().put("context",new JSONObject(snapshot.toString()));}
 static JSONObject unconfirmed(String id){return new JSONObject().put("display_text","未知");}}

