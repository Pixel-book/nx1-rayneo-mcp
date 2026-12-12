// Synthetic contact IDs, names, numbers and message bodies only.
package io.seagull.nx1.display;
import java.io.*;import java.util.*;import org.json.*;

public final class WechatReadAdapterTest {
    static int checks;
    static void check(boolean condition,String reason){checks++;if(!condition)throw new AssertionError(reason);}
    static JSONObject obj(Object... pairs)throws Exception{return WechatWire.obj(pairs);}
    static JSONObject message(String chat,String id,String direction,int second)throws Exception {
        return obj("id",id,"threadId",chat,"direction",direction,"createdAt",String.format(Locale.ROOT,"2026-12-07T01:00:%02dZ",second),"type",1,"body","LOCAL_SAMPLE","recalledAt",JSONObject.NULL);
    }
    static JSONObject chat(String id,String message,int second)throws Exception {
        return obj("id",id,"displayName","样例"+id,"kind","direct","unreadCount",0,"lastMessage",obj("id",message,"createdAt",String.format(Locale.ROOT,"2026-12-07T01:00:%02dZ",second)));
    }
    static JSONObject page(JSONArray items,Object cursor)throws Exception{return obj("items",items,"nextCursor",cursor,"coverage",obj("partial",false));}
    static final class Fake implements WechatWire.Read {
        final Queue<JSONObject> chats=new ArrayDeque<>(),contacts=new ArrayDeque<>();
        final Map<String,Queue<JSONObject>> messages=new HashMap<>();
        final List<String> calls=new ArrayList<>();int identities,contactCalls,messageCalls;boolean switchAccount,offline;long time;
        long expires=Long.MAX_VALUE,statusCost,listCost,messageCost,secondMessageCost;int failMessageAt;boolean finalTimeout;int deniedStatus;
        final List<Long> limits=new ArrayList<>();final List<String> queries=new ArrayList<>();
        void add(String id,JSONObject response){messages.computeIfAbsent(id,key->new ArrayDeque<>()).add(response);}
        public long remainingMillis(){return expires==Long.MAX_VALUE?Long.MAX_VALUE:Math.max(0,expires-time);}
        public JSONObject tool(String name,JSONObject args,long maxMillis)throws Exception {
            check(maxMillis>0 && maxMillis<=4000,"positive bounded individual request");
            check(maxMillis<=remainingMillis(),"individual request cannot exceed outer remaining deadline");limits.add(maxMillis);
            long cost=name.equals("wechat_get_connection_status")?statusCost:name.equals("wechat_list_chats")?listCost:messageCost;
            if(name.equals("wechat_get_messages") && messageCalls==1 && secondMessageCost>0)cost=secondMessageCost;
            if(name.equals("wechat_get_connection_status") && identities==1 && finalTimeout)cost=maxMillis+1;
            if(cost>maxMillis){time+=maxMillis;throw new java.net.SocketTimeoutException("synthetic timeout");}
            time+=cost;
            if(name.equals("wechat_get_messages") && failMessageAt==messageCalls+1) {
                if(deniedStatus!=0)throw new WechatWire.Problem(deniedStatus);
                throw new IOException("synthetic later read failure");
            }
            return tool(name,args);
        }
        public JSONObject tool(String name,JSONObject args)throws Exception {
            calls.add(name);
            if(name.equals("wechat_get_connection_status")){int prior=identities++;return obj("accountId",switchAccount && prior>0?"other":"local-account","authenticated",true,"identityVerified",true,"state",offline?"offline":"online");}
            if(name.equals("wechat_list_chats")){check(!args.getBoolean("includePreview"),"no monitored preview");check(args.getInt("limit")==40,"bounded chats");return chats.remove();}
            if(name.equals("wechat_get_messages")){messageCalls++;check("native".equals(args.getString("source")),"normal history only");return messages.get(args.getString("chatId")).remove();}
            if(name.equals("wechat_search_contacts")){contactCalls++;queries.add(args.optString("query",""));check(!args.has("query")||!args.getString("query").isEmpty()&&args.getString("query").length()<=128,"bounded owner query or numeric hint");check(args.getInt("limit")==200,"bounded contacts");return contacts.remove();}
            throw new AssertionError("unexpected tool "+name);
        }
    }
    static String phonetic(String value){return value.replace("小林","xiaolin").replace("晓琳","xiaolin").replace("张三","zhangsan").replace("章三","zhangsan")
            .replace("古星合","guxinghe").replace("顾星河","guxinghe").replace("古星合","guxinghe").replace("故星禾","guxinhe");}
    static WechatReadAdapter adapter(Fake fake){return new WechatReadAdapter(fake,()->fake.time,new WechatContactCandidates(WechatReadAdapterTest::phonetic));}
    static JSONObject contact(String id,String name)throws Exception{return obj("id",id,"username",id,"nickname",name,"remark","");}
    static void forbidden(Fake fake){check(!fake.calls.contains("wechat_get_listening_rules"),"no standing listening prerequisite");check(!fake.calls.contains("wechat_send_message"),"never sends");}
    static void waiting()throws Exception {
        Fake f=new Fake();JSONArray chats=new JSONArray();
        for(int i=0;i<3;i++){String id="wxid_"+i;chats.put(chat(id,"m"+i,i));f.add(id,page(new JSONArray().put(message(id,"m"+i,i==0?"incoming":i==1?"outgoing":"unknown",i)),JSONObject.NULL));}
        f.chats.add(page(chats,JSONObject.NULL));JSONObject r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==1,"only incoming waits");JSONObject last=r.getJSONArray("items").getJSONObject(0).getJSONObject("lastMessage");
        check(last.getBoolean("read"),"already read can wait");check(!last.getBoolean("mine"),"incoming retained");check(last.getString("id").equals("m0"),"stable id retained");
        check(last.getLong("sequence")==0,"single anchored row has neutral sequence");check(r.getBoolean("partial"),"unknown direction partial");forbidden(f);
    }
    static void anchor()throws Exception {
        Fake f=new Fake();f.chats.add(page(new JSONArray().put(chat("wxid_a","old",1)),JSONObject.NULL));
        f.add("wxid_a",page(new JSONArray().put(message("wxid_a","new","incoming",2)),JSONObject.NULL));
        JSONObject r=adapter(f).recent(true);check(r.getJSONArray("items").length()==0,"newer anchor not falsely waiting");check(r.getBoolean("partial"),"changed anchor partial");
        f=new Fake();f.chats.add(page(new JSONArray().put(chat("wxid_a","m",1)),JSONObject.NULL));
        f.add("wxid_a",page(new JSONArray(),"older"));f.add("wxid_a",page(new JSONArray().put(message("wxid_a","m","incoming",1)),JSONObject.NULL));
        r=adapter(f).recent(false);check(r.getJSONArray("items").length()==1,"empty page cursor continued");check(f.messageCalls==2,"anchor bounded continuation");
        f=new Fake();f.chats.add(page(new JSONArray().put(chat("wxid_a","m",1)),JSONObject.NULL));
        JSONObject quote=message("wxid_a","m","outgoing",1).put("type",49).put("body","PRIVATE_QUOTE").put("quote",message("wxid_a","q","incoming",0));
        f.add("wxid_a",page(new JSONArray().put(quote),JSONObject.NULL));r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==0,"quote outer outgoing governs waiting");check(!r.toString().contains("PRIVATE_QUOTE"),"quote originals not copied");
    }
    static void conversation()throws Exception {
        Fake f=new Fake();f.add("wxid_a",page(new JSONArray().put(message("wxid_a","new","outgoing",5)).put(message("wxid_a","tie","incoming",5)).put(message("wxid_b","foreign","incoming",4)),"older"));
        f.add("wxid_a",page(new JSONArray().put(message("wxid_a","new","outgoing",5)).put(message("wxid_a","old","incoming",1)),"more"));
        JSONObject r=adapter(f).conversation("wxid_a","样例");JSONArray rows=r.getJSONArray("items");
        check(rows.length()==3,"dedupe and no foreign thread");check(rows.getJSONObject(0).getString("id").equals("new"),"newest first");
        check(rows.getJSONObject(0).getLong("sequence")>rows.getJSONObject(1).getLong("sequence"),"tied source order retained");
        check(r.getBoolean("source_order_only"),"does not assert server sequence");check(r.getBoolean("partial"),"remaining history partial");check(f.messageCalls==2,"two pages max");forbidden(f);
        f=new Fake();JSONObject unknown=message("wxid_a","m","unknown",1);f.add("wxid_a",page(new JSONArray().put(unknown),JSONObject.NULL));
        r=adapter(f).conversation("wxid_a","样例");check(r.getJSONArray("items").getJSONObject(0).isNull("mine"),"unknown direction is not incoming");
        check(r.getBoolean("partial"),"unknown direction explicitly partial");
        f=new Fake();f.switchAccount=true;f.add("wxid_a",page(new JSONArray(),JSONObject.NULL));
        boolean rejected=false;try{adapter(f).conversation("wxid_a","样例");}catch(IOException expected){rejected=true;}check(rejected,"account changes discard read");
        f=new Fake();f.offline=true;rejected=false;try{adapter(f).conversation("wxid_a","样例");}catch(IOException expected){rejected=true;}check(rejected && f.messageCalls==0,"offline identity stops read");
        f=new Fake();f.add("wxid_a",page(new JSONArray().put(message("wxid_a","wrong-account","incoming",1).put("accountId","other")),JSONObject.NULL));
        r=adapter(f).conversation("wxid_a","样例");check(r.getJSONArray("items").length()==0 && r.getBoolean("partial"),"foreign account message excluded");
    }
    static void candidateMatch()throws Exception {
        WechatContactCandidates matcher=new WechatContactCandidates(WechatReadAdapterTest::phonetic);
        JSONArray contacts=new JSONArray().put(contact("wxid_1","小林1")).put(contact("wxid_2","小林2")).put(contact("wxid_3","晓琳"));
        List<JSONObject> found=matcher.rank("小林二",contacts);check(found.size()==1 && found.get(0).getString("chatId").equals("wxid_2"),"spoken suffix selects candidate for matching digit only");
        found=matcher.rank("小林２",contacts);check(found.size()==1 && found.get(0).getString("chatId").equals("wxid_2"),"fullwidth digit normalization");
        found=matcher.rank("小林3",contacts);check(found.isEmpty(),"different explicit suffix is not approximate");
        found=matcher.rank("小林",contacts);check(found.size()==3,"omitted suffix and homophone become candidates");check(found.get(0).getString("match").equals("homophone"),"same phonetics rank before suffix");
        contacts=new JSONArray().put(contact("wxid_x","张三")).put(contact("wxid_y","章三")).put(contact("wxid_x","张三")).put(contact("group@chatroom","张三"));
        found=matcher.rank("张三",contacts);check(found.size()==2,"stable ID dedupe and groups removed");check(found.get(0).getString("match").equals("exact"),"exact first");check(found.get(1).getString("match").equals("homophone"),"homophone retained for confirmation");
        found=matcher.rank("abcde",new JSONArray().put(contact("wxid_t","abcxe")));check(found.size()==1,"nearby latin spelling");
        found=new WechatContactCandidates(value->{throw new IllegalArgumentException();}).rank("小林二",new JSONArray().put(contact("wxid_2","小林2")));
        check(found.size()==1,"unavailable phonetic fallback retains numeric match");
        found=matcher.rank("小林幺",new JSONArray().put(contact("wxid_digit","小林1")));
        check(found.size()==1 && found.get(0).getString("match").equals("spoken_number"),"phone pronunciation yao maps to one");
        contacts=new JSONArray().put(contact("wxid_phone","顾星河0426")).put(contact("wxid_other_phone","顾星河0425"));
        found=matcher.rank("古星合零四二六",contacts);
        check(found.size()==1 && found.get(0).getString("chatId").equals("wxid_phone"),"homophone name plus spoken zero six yao three ranks only matching digits");
        Fake phone=new Fake();phone.contacts.add(page(contacts,JSONObject.NULL));JSONObject result=adapter(phone).contacts("古星合零四二六");
        check(result.getBoolean("confirmation_required") && result.getJSONArray("items").length()==1,"spoken phone candidate still requires explicit confirmation");forbidden(phone);
    }
    static void voiceContacts()throws Exception {
        WechatContactCandidates matcher=new WechatContactCandidates(WechatReadAdapterTest::phonetic);
        JSONArray rows=new JSONArray().put(contact("wxid_good","顾星河0426")).put(contact("wxid_bad","顾星河0425"));
        for(String query:new String[]{"古星合 ０四二6","故星禾零４二六","顾星河0四26","零四二六","0426"}) {
            Fake f=new Fake();f.contacts.add(page(rows,JSONObject.NULL));
            JSONObject answer=adapter(f).contacts(query);
            check(f.queries.equals(Collections.singletonList("0426")),"search stable suffix before bounded directory scan");
            check(answer.getBoolean("confirmation_required") && answer.getJSONArray("items").length()==1
                    && answer.getJSONArray("items").getJSONObject(0).getString("chatId").equals("wxid_good"),"mixed digits, numeric-only or phonetic number");
            forbidden(f);
        }
        Fake f=new Fake();f.contacts.add(page(new JSONArray(),JSONObject.NULL));f.contacts.add(page(rows,JSONObject.NULL));
        JSONObject answer=adapter(f).contacts("古星合零四二六");
        check(f.queries.equals(Arrays.asList("0426",""))&&answer.getJSONArray("items").length()==1,"empty short-number index falls back locally");
        f=new Fake();f.contacts.add(page(rows,"cursor"));f.contacts.add(page(new JSONArray().put(contact("wxid_second","古星合0426")),JSONObject.NULL));
        answer=adapter(f).contacts("古星合零四二六");
        check(f.queries.equals(Arrays.asList("0426","0426"))&&answer.getJSONArray("items").length()==2,"keep numeric prefix through pagination");
        f=new Fake();f.contacts.add(page(rows,JSONObject.NULL));f.switchAccount=true;boolean blocked=false;
        try{adapter(f).contacts("0426");}catch(IOException changed){blocked=true;}check(blocked,"account check before exposing candidate");forbidden(f);
        check(matcher.rank("故星禾0427",rows).isEmpty(),"similar name cannot override a conflicting number");
        check(matcher.rank("张三０四二六",new JSONArray().put(contact("wxid_3","张三0426"))).size()==1,"name ending with Chinese number retains its last character");
        check(matcher.rank("学生会小周",new JSONArray().put(contact("wxid_alias","A").put("alias","学生会小周"))).size()==1,"alias is a candidate");
        check(matcher.rank("数学组",new JSONArray().put(contact("wxid_d","B").put("displayName","数学组"))).size()==1,"display name match");
        check(matcher.rank("阿林",new JSONArray().put(contact("wxid_p","初中阿林（社团）"))).size()==1,"fragment in decorated remark");
        List<JSONObject> same=matcher.rank("老周",new JSONArray().put(contact("wxid_1111","大周").put("remark","老周"))
                .put(contact("wxid_2222","小周").put("remark","老周")));
        check(same.size()==2 && same.get(0).getString("label").contains("大周") && same.get(1).getString("label").contains("小周"),"duplicate remarks use nickname to disambiguate");
        same=matcher.rank("老周",new JSONArray().put(contact("wxid_1111","老周")).put(contact("wxid_2222","老周")));
        check(same.size()==2 && !same.get(0).getString("label").equals(same.get(1).getString("label"))
                && !same.get(0).getString("label").contains("wxid_"),"identical labels need distinct short hints");
        check(matcher.rank("0426",new JSONArray().put(contact("wxid_t","老周0426").put("kind","group"))).isEmpty(),"numeric hint cannot select a group");
        check(matcher.rank("故星禾",new JSONArray().put(contact("wxid_t","顾星河0426"))).size()==1,"omitted numeric suffix still permits near phonetic name candidates");
        for(String query:new String[]{"文件传输助手","微信文件传输助手","文件助手","file helper"}) {
            List<JSONObject> helper=matcher.rank(query,new JSONArray().put(contact("filehelper","文件传输助手")));
            check(helper.size()==1&&helper.get(0).getString("chatId").equals("filehelper"),"native file helper row can match explicit alias");
            check(matcher.rank(query,new JSONArray()).isEmpty(),"no source row means no invented helper candidate");
        }
        f=new Fake();f.contacts.add(page(new JSONArray().put(contact("wxid_far","远处同学")),JSONObject.NULL));
        answer=adapter(f).contacts("远处同学");
        check(f.queries.equals(Collections.singletonList("远处同学"))&&answer.getJSONArray("items").length()==1,"direct owner name search is not limited to an arbitrary first 600 directory rows");
    }
    static void bounds()throws Exception {
        Fake f=new Fake();for(int p=0;p<3;p++)f.contacts.add(page(new JSONArray().put(contact("wxid_"+p,"张三")),"c"+p));
        JSONObject r=adapter(f).contacts("张三");check(f.contactCalls==3,"three contact pages maximum");check(r.getBoolean("partial"),"unread directory partial");
        check(r.getBoolean("confirmation_required"),"never implicitly selects exact contact");check(r.getJSONArray("items").length()==3,"candidate display maximum three");forbidden(f);
        f=new Fake();JSONArray five=new JSONArray();for(int i=0;i<5;i++)five.put(contact("wxid_"+i,"张三"));f.contacts.add(page(five,JSONObject.NULL));
        r=adapter(f).contacts("张三");check(r.getJSONArray("items").length()==3 && r.getBoolean("partial"),"candidate truncation partial");
        f=new Fake();f.contacts.add(page(new JSONArray(),"repeat"));f.contacts.add(page(new JSONArray(),"repeat"));r=adapter(f).contacts("张三");
        check(f.contactCalls==2 && r.getBoolean("partial"),"repeating cursor stops partial");
        f=new Fake();JSONArray chats=new JSONArray();for(int i=0;i<9;i++){String id="wxid_"+i;chats.put(chat(id,"m"+i,i));f.add(id,page(new JSONArray().put(message(id,"m"+i,"incoming",i)),JSONObject.NULL));}
        f.chats.add(page(chats,JSONObject.NULL));r=adapter(f).recent(false);check(f.messageCalls==3 && r.getJSONArray("items").length()==3 && r.getBoolean("partial"),"three displayed conversations maximum; remaining directory partial");
        check(r.getString("display_text").contains("LOCAL_SAMPLE"),"latest message excerpt shown");
        f=new Fake();f.contacts.add(page(new JSONArray().put(contact("wxid_f","张三").put("accountId","other")),JSONObject.NULL));
        r=adapter(f).contacts("张三");check(r.getJSONArray("items").length()==0 && r.getBoolean("partial"),"foreign account contact excluded");
        f=new Fake();f.contacts.add(page(new JSONArray(),JSONObject.NULL).put("coverage",true));f.contacts.add(page(new JSONArray(),JSONObject.NULL));r=adapter(f).contacts("张三");
        check(r.getBoolean("partial"),"malformed coverage is not complete");
    }
    static Fake two()throws Exception {
        Fake f=new Fake();JSONArray rows=new JSONArray();
        for(int i=0;i<2;i++){String chat="wxid_"+i;rows.put(chat(chat,"m"+i,i));f.add(chat,page(new JSONArray().put(message(chat,"m"+i,"incoming",i)),JSONObject.NULL));}
        f.chats.add(page(rows,JSONObject.NULL));return f;
    }
    static void deadline()throws Exception {
        Fake f=two();f.expires=4200;f.statusCost=100;f.listCost=100;f.messageCost=1800;
        JSONObject r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==1 && r.getBoolean("partial"),"slow later reads do not discard verified first result");
        check(f.messageCalls==1 && f.identities==2,"stop before another expensive read, still final identity check");
        check(f.time<4200 && r.getJSONArray("partial_reasons").toString().contains("time_limit"),"remaining deadline, not a fresh eighteen seconds");forbidden(f);
        f=two();f.expires=5000;f.statusCost=100;f.messageCost=200;f.secondMessageCost=9000;r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==1 && f.identities==2 && f.time<5000,"a later socket timeout stops within reserve and keeps first verified row");
        check(r.getBoolean("partial") && r.getJSONArray("partial_reasons").toString().contains("time_limit"),"socket timeout is explicitly partial");
        f=two();f.expires=5000;f.statusCost=100;f.failMessageAt=2;
        r=adapter(f).recent(true);check(r.getJSONArray("items").length()==1 && r.getBoolean("partial"),"later I/O failure keeps prior checked result");
        check(r.getJSONArray("partial_reasons").toString().contains("read_unavailable") && f.identities==2,"partial failure still verifies ending account");
        f=two();f.messages.get("wxid_1").clear();f.add("wxid_1",obj("items",true));r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==1 && r.getBoolean("partial") && f.identities==2,"later malformed response keeps independently checked rows");
        check(r.getJSONArray("partial_reasons").toString().contains("source_invalid"),"malformed later response never labeled complete");
        f=two();f.expires=5000;f.statusCost=100;f.failMessageAt=2;f.switchAccount=true;
        boolean denied=false;try{adapter(f).recent(true);}catch(IOException expected){denied=true;}check(denied,"account switch rejects partial items");
        f=two();f.expires=5000;f.statusCost=100;f.failMessageAt=2;f.finalTimeout=true;
        denied=false;try{adapter(f).recent(true);}catch(IOException expected){denied=true;}check(denied,"unknown ending identity cannot publish partial items");
        f=two();f.failMessageAt=2;f.deniedStatus=401;
        denied=false;try{adapter(f).recent(true);}catch(WechatWire.Problem expected){denied=true;}check(denied,"authorization failure not softened into data success");
        f=two();f.expires=1300;f.statusCost=100;r=adapter(f).recent(true);
        check(f.messageCalls==0 && !f.calls.contains("wechat_list_chats") && f.identities==2,"near deadline reserves identity check without new data call");
        check(r.getBoolean("partial") && r.getJSONArray("items").length()==0,"no budget means incomplete, never complete zero");
        f=two();f.expires=7000;f.statusCost=100;f.listCost=5000;
        r=adapter(f).recent(true);check(r.getBoolean("partial") && f.identities==2 && f.time<7000,"list call capped before outer deadline; final identity still runs");
        check(r.getString("display_text").equals("这次未能确认待回复会话，查询未完成，可稍后重试。")&&!r.getString("display_text").contains("0个"),"failed first list is unconfirmed, never a zero waiting-count claim");
        f=two();f.expires=5200;f.statusCost=100;f.listCost=2000;f.messageCost=500;r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==1 && f.messageCalls==1,"slow directory still permits first result, then avoids another unaffordable read");
        f=new Fake();JSONArray rows=new JSONArray();for(int i=0;i<3;i++){String chat="wxid_"+i;rows.put(chat(chat,"m"+i,i));f.add(chat,page(new JSONArray().put(message(chat,"m"+i,"incoming",i)),JSONObject.NULL));}
        f.chats.add(page(rows,JSONObject.NULL));r=adapter(f).recent(true);
        check(r.getJSONArray("items").length()==3 && !r.getBoolean("partial") && f.identities==2,"exactly three fully checked chats are not falsely truncated");
    }
    static void paging()throws Exception {
        Fake f=new Fake();JSONArray first=new JSONArray(),second=new JSONArray();
        for(int i=0;i<5;i++) {
            String id="wxid_"+i;JSONObject row=chat(id,"m"+i,i);
            if(i<3)first.put(row);if(i>=2)second.put(row);
            f.add(id,page(new JSONArray().put(message(id,"m"+i,"incoming",i)),JSONObject.NULL));
        }
        f.chats.add(page(first,"next-page"));f.chats.add(page(second,JSONObject.NULL));
        WechatReadAdapter.Page one=adapter(f).recentPage(true,null);
        check(one.answer.getJSONArray("items").length()==3&&one.answer.getBoolean("has_more"),"first scan yields bounded three with cursor retained");
        WechatReadAdapter.Page two=adapter(f).recentPage(true,one.scan);
        check(two.answer.getJSONArray("items").length()==2&&two.answer.getBoolean("scan_complete")&&!two.answer.getBoolean("has_more"),"source overlap removed and last page correctly exhausted");
        check(f.messageCalls==5&&f.identities==4&&one.scan.index==3&&one.scan.seen.size()==3,"no duplicate history reads and prior cursor immutable");
        for(int i=0;i<2;i++)check(!two.answer.getJSONArray("items").getJSONObject(i).getString("chatId").equals("wxid_2"),"no repeated overlapping row");
        f=new Fake();JSONArray rows=new JSONArray();
        for(int i=0;i<10;i++){String id="wxid_"+i;rows.put(chat(id,"m"+i,i));f.add(id,page(new JSONArray().put(message(id,"m"+i,"outgoing",i)),JSONObject.NULL));}
        f.chats.add(page(rows,JSONObject.NULL));one=adapter(f).recentPage(true,null);
        check(one.answer.getJSONArray("items").length()==0&&one.answer.getBoolean("partial")&&one.answer.getBoolean("has_more")&&f.messageCalls==8,"unreplied scan cap keeps rest instead of claiming zero complete");
        two=adapter(f).recentPage(true,one.scan);
        check(two.answer.getJSONArray("items").length()==0&&two.answer.getBoolean("scan_complete")&&f.messageCalls==10,"all outgoing is only complete after rest actually inspected");
        f=two();f.expires=1300;f.statusCost=100;one=adapter(f).recentPage(true,null);
        check(one.answer.getBoolean("has_more")&&one.answer.getJSONArray("items").length()==0&&!one.scan.loaded,"pre-list timeout is resumable");
        f.expires=10000;two=adapter(f).recentPage(true,one.scan);
        check(two.answer.getJSONArray("items").length()==2&&two.answer.getBoolean("scan_complete"),"initial timeout next begins same mode and completes source");
        f=new Fake();f.chats.add(page(new JSONArray().put(chat("wxid_bad","m",1)),JSONObject.NULL));
        f.add("wxid_bad",page(new JSONArray().put(message("wxid_bad","m","unknown",1)),JSONObject.NULL));one=adapter(f).recentPage(true,null);
        check(!one.answer.getBoolean("has_more")&&!one.answer.getBoolean("scan_complete")&&one.answer.getBoolean("partial"),"unverifiable final row leaves explicit gap not fabricated completion");
        forbidden(f);
    }
    public static void main(String[] args)throws Exception {waiting();anchor();conversation();candidateMatch();voiceContacts();bounds();deadline();paging();System.out.println("PASS WechatReadAdapter synthetic-only checks="+checks);}
}
