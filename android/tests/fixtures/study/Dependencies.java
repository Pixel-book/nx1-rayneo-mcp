package io.seagull.nx1.display;
import android.content.Context;import org.json.*;import java.util.*;import java.io.*;import java.security.*;import java.nio.charset.*;
final class OfficialVoiceAccess {static final String HOST="com.rayneo.venus.pub";static int verifiedUid(Context c){return 123;}}
final class WechatVoiceStore {
 static Map<String,Entry> entries=new HashMap<>();static int reserves,markers,finishes;static String lastUtterance="",mode="";
 static class Entry{String hash;JSONObject saved;boolean marked;Entry(String h,JSONObject s){hash=h;saved=s;}}
 static void reset(){entries.clear();reserves=markers=finishes=0;lastUtterance="";mode="";}
 WechatVoiceStore(Context c){}
 static boolean validId(String s){return s!=null&&s.matches("vx-[0-9a-f]{64}");}
 static final class Reservation{final boolean created;final JSONObject result;Reservation(boolean c,JSONObject r){created=c;result=r;}}
 static String hash(String s)throws Exception{byte[] d=MessageDigest.getInstance("SHA-256").digest(s.getBytes(StandardCharsets.UTF_8));StringBuilder b=new StringBuilder();for(byte x:d)b.append(String.format(java.util.Locale.ROOT,"%02x",x&255));return b.toString();}
 Reservation reserve(String id,String utterance,long now)throws Exception {
  reserves++;lastUtterance=utterance;if(mode.equals("reserve_fail"))throw new IOException("PRIVATE_STORE_ERROR");
  String h=hash(utterance);Entry old=entries.get(id);
  if(old!=null){if(!h.equals(old.hash))return new Reservation(false,outcome("request_conflict",null,id,"","",true));
   return new Reservation(false,new JSONObject(old.saved.toString()).put("cached",true));}
  JSONObject pending=outcome("unconfirmed",null,id,"","",false);entries.put(id,new Entry(h,pending));return new Reservation(true,pending);
 }
 JSONObject status(String id)throws Exception{return entries.containsKey(id)?new JSONObject(entries.get(id).saved.toString()).put("cached",true):outcome("not_found",null,id,"","",true);}
 void markSubmitted(String id,JSONObject args,long now)throws Exception{
  if(mode.equals("marker_fail"))throw new IOException("PRIVATE_MARKER_ERROR");
  Entry e=entries.get(id);if(e==null||e.marked)throw new IOException("duplicate_marker");
  if(args.length()!=4||!id.equals(args.getString("idempotencyKey"))||!args.getBoolean("requireDirect"))throw new AssertionError("invalid guarded send");
  e.marked=true;markers++;
 }
 JSONObject finish(String id,JSONObject reply,long now)throws Exception {
  finishes++;if(mode.equals("finish_fail"))throw new IOException("PRIVATE_FINISH_ERROR");
  entries.get(id).saved=new JSONObject(reply.toString()).put("cached",false);return entries.get(id).saved;
 }
 static JSONObject outcome(String state,Boolean sent,String id,String chat,String approval,boolean cached)throws Exception{
  return new JSONObject().put("state",state).put("sent",sent==null?JSONObject.NULL:sent).put("idempotencyKey",id)
   .put("chatId",chat).put("approvalId",approval).put("cached",cached);
 }
}
final class WechatInbox {
 static boolean authorized=true;static int runs;static WechatWire.Read fixture;
 interface VoiceOperation<T>{T run(WechatWire.Read api)throws Exception;}
 static WechatInbox voice(Context context){return new WechatInbox();}
 boolean isAuthorized(){return authorized;}
 <T>T withVoiceTools(VoiceOperation<T> work,long timeout)throws Exception {runs++;return work.run(fixture);}
}
