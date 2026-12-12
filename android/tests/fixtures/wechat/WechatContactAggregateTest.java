// Synthetic contact IDs, names, numbers and message bodies only.
package io.seagull.nx1.display;
import java.io.*;import java.util.*;import org.json.*;
public final class WechatContactAggregateTest {
 static int checks;
 static void check(boolean yes,String why){checks++;if(!yes)throw new AssertionError(why);}
 static JSONObject obj(Object...args)throws Exception{return WechatWire.obj(args);}
 static JSONObject contact(String id,String name,String match)throws Exception{return obj("id",id,"username",id,"nickname",name,"remark","","match",match);}
 static JSONObject page(String query,JSONArray items)throws Exception{return obj("accountId","local-a","identityVerifiedBefore",true,"identityVerifiedAfter",true,
   "source","native","query",query,"requiresSelection",true,"items",items,"partial",false,"partialReasons",new JSONArray(),"scanComplete",true);}
 static final class Api implements WechatWire.Read {
  Queue<JSONObject> replies=new ArrayDeque<>();List<JSONObject> arguments=new ArrayList<>();int calls,statusCalls;long remaining=10000;IOException fail;
  public boolean supportsContactCandidates(){return true;}public long remainingMillis(){return remaining;}
  public JSONObject tool(String name,JSONObject args)throws Exception {
   if(name.equals("wechat_get_connection_status")){statusCalls++;return obj("accountId","local-a","authenticated",true,"identityVerified",true,"state","online");}
   throw new AssertionError("unexpected non-contact tool "+name);
  }
  public JSONObject tool(String name,JSONObject args,long timeout)throws Exception {
   if(name.equals("wechat_get_connection_status"))return tool(name,args);
   check(name.equals("wechat_get_voice_contact_candidates"),"one aggregate contact call, no list or history fallback");
   check(timeout>0&&timeout<=8000&&timeout<remaining,"contact request stays in original remaining budget");
   check(args.getInt("limit")==3&&args.getLong("budgetMs")>=1000&&args.getLong("budgetMs")<=6000,"fixed candidate count and server budget");
   calls++;arguments.add(new JSONObject(args.toString()));if(fail!=null)throw fail;return replies.remove();
  }
 }
 static WechatReadAdapter adapter(Api api){return new WechatReadAdapter(api,()->0L,new WechatContactCandidates(value->value));}
 static void positive()throws Exception {
  String query="古星合";Api api=new Api();
  api.replies.add(page(query,new JSONArray().put(contact("wxid_fixture_exact","顾星河0426","homophone"))));
  JSONObject answer=adapter(api).contacts(query);
  check(api.calls==1&&api.statusCalls==0&&api.arguments.get(0).getString("query").equals(query),"original ASR query not silently corrected, one RPC includes both identities");
  check(answer.getBoolean("confirmation_required")&&answer.getJSONArray("items").getJSONObject(0).getString("chatId").equals("wxid_fixture_exact"),
    "server phonetic candidate survives different phone phonetics and is never selected automatically");
  for(String alias:new String[]{"文件传输助手","文件助手","filehelper"}) {
   api.replies.add(page(alias,new JSONArray().put(contact("filehelper","文件传输助手","helper_alias"))));
   answer=adapter(api).contacts(alias);check(answer.getJSONArray("items").getJSONObject(0).getString("chatId").equals("filehelper"),"native verified helper selectable through alias");
  }
  api.replies.add(page("文件助手",new JSONArray()));answer=adapter(api).contacts("文件助手");
  check(answer.getJSONArray("items").length()==0,"helper not invented if source returns nothing");
  api.replies.add(page(query,new JSONArray()).put("partial",true).put("scanComplete",false).put("partialReasons",new JSONArray().put("budget_exhausted")));
  answer=adapter(api).contacts(query);check(answer.getBoolean("partial")&&answer.getJSONArray("partial_reasons").getString(0).equals("time_limit"),"incomplete empty result remains explicit timeout");
  api.fail=new IOException("voice_contacts_timeout");boolean failed=false;try{adapter(api).contacts(query);}catch(IOException error){failed=true;}
  check(failed&&api.statusCalls==0,"aggregate failure never falls back to a slow directory scan");
 }
 static void hostile()throws Exception {
  String q="样例";List<JSONObject> bad=new ArrayList<>();
  bad.add(page(q,new JSONArray()).put("identityVerifiedBefore",false));bad.add(page(q,new JSONArray()).put("identityVerifiedAfter",false));
  bad.add(page(q,new JSONArray()).put("requiresSelection",false));bad.add(page(q,new JSONArray()).put("query","different"));
  bad.add(page(q,new JSONArray()).put("accountId",""));bad.add(page(q,new JSONArray()).put("source","preview"));
  bad.add(page(q,new JSONArray()).put("partial",true));bad.add(page(q,new JSONArray()).put("partialReasons",new JSONArray().put("unknown")));
  JSONArray many=new JSONArray();for(int i=0;i<4;i++)many.put(contact("wxid_"+i,"样例","exact"));bad.add(page(q,many));
  bad.add(page(q,new JSONArray().put(contact("group@chatroom","样例","exact"))));
  bad.add(page(q,new JSONArray().put(contact("wxid_x","样例","untrusted"))));
  bad.add(page(q,new JSONArray().put(contact("wxid_x","样例","helper_alias"))));
  bad.add(page(q,new JSONArray().put(contact("wxid_x","样例","exact").put("accountId","other"))));
  bad.add(page(q,new JSONArray().put(contact("wxid_x","样例","exact").put("username","wxid_other"))));
  bad.add(page(q,new JSONArray().put(contact("wxid_x","样例","exact").put("nickname",new JSONObject()))));
  bad.add(page(q,new JSONArray().put(contact("wxid_x","样例","exact")).put(contact("wxid_x","样例","exact"))));
  for(JSONObject response:bad){Api api=new Api();api.replies.add(response);boolean failed=false;try{adapter(api).contacts(q);}catch(IOException|JSONException error){failed=true;}
   check(failed&&api.calls==1&&api.statusCalls==0,"invalid candidate response discarded, not repaired into another recipient");}
  Api api=new Api();api.remaining=1000;boolean failed=false;try{adapter(api).contacts(q);}catch(java.net.SocketTimeoutException error){failed=true;}
  check(failed&&api.calls==0,"expired budget cannot start candidate read");
 }
 public static void main(String[] args)throws Exception{positive();hostile();System.out.println("PASS contact aggregate checks="+checks+" real_network=0 sends=0");}
}
