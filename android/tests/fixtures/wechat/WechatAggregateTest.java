// Synthetic contact IDs, names, numbers and message bodies only.
package io.seagull.nx1.display;
import java.io.*;import java.net.SocketTimeoutException;import java.util.*;import org.json.*;
public final class WechatAggregateTest {
 static int checks;
 static void check(boolean yes,String why){checks++;if(!yes)throw new AssertionError(why);}
 static JSONObject obj(Object...args)throws Exception{return WechatWire.obj(args);}
 static JSONObject item(int n)throws Exception{return obj("chatId","wxid_"+n,"label","样例"+n,"lastMessage",obj("id","m"+n,"text","本地样例","time",1800000000000L+n,"mine",false,"read",JSONObject.NULL,"sequence",0));}
 static JSONObject page(int start,int count,String next,boolean partial,String...reasons)throws Exception {
  JSONArray items=new JSONArray();for(int i=start;i<start+count;i++)items.put(item(i));
  return obj("accountId","local-account","identityVerifiedBefore",true,"identityVerifiedAfter",true,"source","native","mode","pending",
    "items",items,"nextCursor",next==null?JSONObject.NULL:next,"partial",partial,"partialReasons",new JSONArray(Arrays.asList(reasons)),"scanComplete",next==null&&!partial);
 }
 static final class Api implements WechatWire.Read {
  Queue<JSONObject> replies=new ArrayDeque<>();List<JSONObject> arguments=new ArrayList<>();int calls;long remaining=10000;IOException fail;
  public boolean supportsInboxPage(){return true;}public long remainingMillis(){return remaining;}
  public JSONObject tool(String name,JSONObject args)throws Exception{throw new AssertionError("unbounded call");}
  public JSONObject tool(String name,JSONObject args,long timeout)throws Exception {
   check(name.equals("wechat_get_voice_inbox_page"),"one fixed aggregate tool, no slow read fallback");
   check(timeout>0&&timeout<=8000&&timeout<remaining,"RPC bounded by existing whole-round remainder");
   check(args.getInt("budgetMs")>=1000&&args.getInt("budgetMs")<=6000,"server execution budget bounded");
   calls++;arguments.add(new JSONObject(args.toString()));if(fail!=null)throw fail;return replies.remove();
  }
 }
 static WechatReadAdapter adapter(Api api){return new WechatReadAdapter(api,()->0L,new WechatContactCandidates(value->value));}
 static void happy()throws Exception {
  Api api=new Api();api.replies.add(page(1,3,"cursor-next",true,"result_limit"));
  WechatReadAdapter.Page first=adapter(api).recentPage(true,null);
  check(api.calls==1&&!api.arguments.get(0).has("cursor")&&first.answer.getJSONArray("items").length()==3,"first page is one business RPC");
  check(first.scan.remote&&first.scan.seen.size()==3&&first.answer.getBoolean("has_more"),"remote cursor and dedupe scope committed with checked identity");
  api.replies.add(page(4,2,null,false));WechatReadAdapter.Page second=adapter(api).recentPage(true,first.scan);
  check(api.calls==2&&api.arguments.get(1).getString("cursor").equals("cursor-next"),"next page forwards same opaque cursor once");
  check(second.answer.getBoolean("scan_complete")&&!second.answer.getBoolean("partial")&&second.scan.seen.size()==5,"complete only after server verified final scope");
  check(first.scan.seen.size()==3&&first.scan.cursor.equals("cursor-next"),"previous successful cursor immutable");
  api.replies.add(page(0,0,null,false).put("scanComplete",false));WechatReadAdapter.Page ended=adapter(api).recentPage(true,second.scan);
  check(api.arguments.get(2).getInt("limit")==0&&ended.answer.getBoolean("scan_complete"),"ended page still verifies account but does not reload messages");
  api.replies.add(page(0,0,"cursor-next",false).put("scanComplete",false));WechatReadAdapter.Page limited=adapter(api).recentPage(true,first.scan,0);
  check(api.arguments.get(3).getInt("limit")==0&&limited.answer.getJSONArray("partial_reasons").toString().contains("scan_limit")&&!limited.answer.getBoolean("scan_complete"),"candidate cap verifies account without cursor advancement or false completion");
 }
 static void timeout()throws Exception {
  Api api=new Api();api.replies.add(page(0,0,"unread-cursor",true,"time_limit"));
  WechatReadAdapter.Page first=adapter(api).recentPage(true,null);check(first.answer.getBoolean("has_more")&&first.scan.seen.isEmpty(),"zero-row partial remains resumable");
  api.fail=new SocketTimeoutException("fixture timeout");boolean caught=false;try{adapter(api).recentPage(true,first.scan);}catch(SocketTimeoutException e){caught=true;}
  check(caught&&api.calls==2&&first.scan.cursor.equals("unread-cursor")&&first.scan.seen.isEmpty(),"lost aggregate response preserves exact last committed cursor");
  api.fail=null;api.replies.add(page(1,2,null,false));WechatReadAdapter.Page next=adapter(api).recentPage(true,first.scan);
  check(api.arguments.get(2).getString("cursor").equals("unread-cursor")&&next.answer.getJSONArray("items").length()==2,"retry uses unchanged cursor without skip");
  api=new Api();api.remaining=1000;boolean expired=false;try{adapter(api).recentPage(true,null);}catch(SocketTimeoutException e){expired=true;}
  check(expired&&api.calls==0,"expired provider budget cannot open another request");
 }
 static void hostile()throws Exception {
  List<JSONObject> invalid=new ArrayList<>();
  invalid.add(page(1,1,null,false).put("identityVerifiedBefore",false));invalid.add(page(1,1,null,false).put("identityVerifiedAfter",false));
  invalid.add(page(1,1,null,false).put("accountId",""));invalid.add(page(1,1,null,false).put("mode","recent"));
  invalid.add(page(1,1,null,false).put("source","preview"));invalid.add(page(1,4,null,false));
  invalid.add(page(1,1,"cursor",false));invalid.add(page(1,1,null,false).put("partial","false"));
  JSONObject duplicate=page(1,1,null,false);duplicate.getJSONArray("items").put(item(1));invalid.add(duplicate);
  JSONObject group=page(1,1,null,false);group.getJSONArray("items").getJSONObject(0).put("chatId","room@chatroom");invalid.add(group);
  for(String key:new String[]{"mine","time","id","read"}) {
   JSONObject bad=page(1,1,null,false);JSONObject last=bad.getJSONArray("items").getJSONObject(0).getJSONObject("lastMessage");
   last.put(key,key.equals("mine")?true:key.equals("time")?"invalid":key.equals("id")?"":"unknown");invalid.add(bad);
  }
  for(JSONObject response:invalid) {
   Api api=new Api();api.replies.add(response);boolean caught=false;try{adapter(api).recentPage(true,null);}catch(IOException|JSONException e){caught=true;}
   check(caught&&api.calls==1,"malformed aggregate cannot become data or trigger legacy round trips");
  }
  Api api=new Api();api.replies.add(page(1,1,"next",true,"result_limit"));WechatReadAdapter.Page first=adapter(api).recentPage(true,null);
  api.replies.add(page(2,1,null,false).put("accountId","different"));boolean changed=false;
  try{adapter(api).recentPage(true,first.scan);}catch(IOException e){changed=e.getMessage().equals("account changed");}
  check(changed&&first.scan.seen.size()==1&&first.scan.cursor.equals("next"),"fresh identity switch rejects entire new page and leaves previous object untouched");
  api.replies.add(page(2,1,"next",true,"result_limit"));boolean same=false;try{adapter(api).recentPage(true,first.scan);}catch(IOException e){same=true;}
  check(same,"nonempty new page cannot advertise unchanged cursor");
  api.replies.add(page(1,1,null,false));boolean repeated=false;try{adapter(api).recentPage(true,first.scan);}catch(IOException e){repeated=true;}
  check(repeated,"overlapping server page cannot silently duplicate displayed peer");
 }
 public static void main(String[] args)throws Exception{happy();timeout();hostile();System.out.println("PASS aggregate read checks="+checks+" real_network=0 sends=0");}
}
