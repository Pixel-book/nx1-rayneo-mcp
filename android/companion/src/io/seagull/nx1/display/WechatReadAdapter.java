package io.seagull.nx1.display;

import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.SocketTimeoutException;
import java.time.Instant;
import java.util.*;
import org.json.*;

/** On-demand reads under the existing read grant; creates no listening rule or send operation. */
final class WechatReadAdapter {
    /** A bounded in-memory scan. Callers commit the returned copy only after identity verification. */
    static final class Scan {
        final boolean waitingOnly;
        String account="",cursor="";
        JSONArray rows=new JSONArray();int index;boolean loaded,finished,remote;
        final Set<String> visited=new HashSet<>(),seen=new HashSet<>(),gaps=new LinkedHashSet<>();
        Scan(boolean waitingOnly){this.waitingOnly=waitingOnly;}
        Scan(Scan old)throws JSONException {
            waitingOnly=old.waitingOnly;account=old.account;cursor=old.cursor;rows=new JSONArray(old.rows.toString());
            index=old.index;loaded=old.loaded;finished=old.finished;remote=old.remote;visited.addAll(old.visited);seen.addAll(old.seen);gaps.addAll(old.gaps);
        }
        boolean hasMore(){return !finished || index<rows.length();}
    }
    static final class Page {
        final Scan scan;final JSONObject answer;
        Page(Scan scan,JSONObject answer){this.scan=scan;this.answer=answer;}
    }
    interface Clock { long now(); }
    private final WechatWire.Read api;
    private final Clock clock;
    private final WechatContactCandidates candidates;
    private long deadline;
    private long lastReadMillis;
    private long finalReserveMillis=1000;
    private static final long FINAL_RESERVE_MS=1000, RETURN_RESERVE_MS=100, CALL_CAP_MS=4000;
    private String expectedAccount;
    private boolean partial;
    private final Set<String> reasons=new LinkedHashSet<>();
    WechatReadAdapter(WechatWire.Read api) {this(api,()->System.nanoTime()/1_000_000L,new WechatContactCandidates());}
    WechatReadAdapter(WechatWire.Read api,Clock clock,WechatContactCandidates candidates) {
        this.api=api;this.clock=clock;this.candidates=candidates;
    }
    static boolean directId(String id) {
        return id!=null && id.matches("[A-Za-z0-9_][A-Za-z0-9_.-]{0,255}") && !id.startsWith("gh_") && !"filehelper".equals(id);
    }
    static boolean contactId(String id) {return "filehelper".equals(id)||directId(id);}
    private void begin(){deadline=clock.now()+Math.min(18000,Math.max(0,api.remainingMillis()));lastReadMillis=0;finalReserveMillis=FINAL_RESERVE_MS;partial=false;expectedAccount=null;reasons.clear();}
    private long remaining(){return Math.max(0,Math.min(deadline-clock.now(),api.remainingMillis()));}
    private boolean budget(){return budget(false);}
    private boolean budget(boolean haveResults){if(remaining()>finalReserveMillis+Math.max(250,haveResults?lastReadMillis:0))return true;mark("time_limit");return false;}
    private void mark(String why){partial=true;reasons.add(why);}
    private JSONObject read(String name,JSONObject args)throws Exception {
        long available=remaining()-finalReserveMillis;
        if(available<=0)throw new SocketTimeoutException("voice_read_deadline");
        long started=clock.now();
        try{return api.tool(name,args,Math.min(CALL_CAP_MS,available));}
        finally{lastReadMillis=Math.max(lastReadMillis,Math.max(0,clock.now()-started));}
    }
    private String identity(boolean finalCheck)throws Exception {
        long available=remaining()-(finalCheck?RETURN_RESERVE_MS:FINAL_RESERVE_MS);
        if(available<=0)throw new SocketTimeoutException("voice_identity_deadline");
        long started=clock.now();
        JSONObject status=api.tool("wechat_get_connection_status",new JSONObject(),Math.min(CALL_CAP_MS,available));
        if(!finalCheck)finalReserveMillis=Math.min(CALL_CAP_MS,Math.max(FINAL_RESERVE_MS,(clock.now()-started)*3/2+RETURN_RESERVE_MS));
        String account=WechatProjection.string(status,"accountId");
        if(!Boolean.TRUE.equals(status.opt("authenticated")) || !Boolean.TRUE.equals(status.opt("identityVerified"))
                || !"online".equals(WechatProjection.string(status,"state")) || account.isEmpty())throw new IOException("account unavailable");
        if(expectedAccount==null)expectedAccount=account;
        return account;
    }
    private void coverage(JSONObject page) {
        JSONObject coverage=page.optJSONObject("coverage");
        if(page.has("coverage") && (coverage==null || !Boolean.FALSE.equals(coverage.opt("partial"))))mark("source_partial");
        JSONObject history=page.optJSONObject("historyCoverage");
        if(history!=null && history.optJSONArray("reasons")!=null && history.optJSONArray("reasons").length()>0)mark("history_partial");
    }
    private String next(JSONObject page,Set<String> seen) {
        Object next=page.opt("nextCursor");
        if(next==null || next==JSONObject.NULL)return "";
        if(!(next instanceof String) || ((String)next).isEmpty() || ((String)next).length()>8192 || !seen.add((String)next)) {
            mark("invalid_cursor");return "";
        }
        return (String)next;
    }
    private JSONObject finish(String account,JSONObject answer)throws Exception {
        if(!account.equals(identity(true)))throw new IOException("account changed");
        return answer.put("account_scope","stickos.wechat."+WechatWire.hash(WechatWire.RESOURCE+"\n"+account))
                .put("partial",partial).put("partial_reasons",new JSONArray(reasons));
    }
    private JSONObject message(JSONObject raw,String chat)throws Exception {
        String id=WechatProjection.string(raw,"id"),direction=WechatProjection.string(raw,"direction");
        if(id.isEmpty() || id.length()>512 || !chat.equals(WechatProjection.string(raw,"threadId")) || !raw.isNull("recalledAt")
                || !raw.isNull("accountId") && !expectedAccount.equals(WechatProjection.string(raw,"accountId"))) {
            mark("message_unverified");return null;
        }
        long time;
        try{time=Instant.parse(raw.getString("createdAt")).toEpochMilli();}catch(Exception invalid){mark("message_unverified");return null;}
        Boolean mine="incoming".equals(direction)?Boolean.FALSE:"outgoing".equals(direction)?Boolean.TRUE:null;
        if(mine==null)mark("direction_unknown");
        int type=raw.optInt("type",-1);
        String text=type==1?WechatProjection.string(raw,"body"):type==49?"引用或分享消息":"非文字消息";
        if(text.isEmpty())text="空文字消息";
        if(text.codePointCount(0,text.length())>400)text=text.substring(0,text.offsetByCodePoints(0,400))+"…";
        return WechatWire.obj("id",id,"text",text,"time",time,"mine",mine==null?JSONObject.NULL:mine,"sequence",0);
    }
    private JSONObject latest(JSONObject chat)throws Exception {
        String id=WechatProjection.string(chat,"id");JSONObject anchor=chat.optJSONObject("lastMessage");
        if(anchor==null || WechatProjection.string(anchor,"id").isEmpty()){mark("missing_anchor");return null;}
        long anchorTime;
        try{anchorTime=Instant.parse(anchor.getString("createdAt")).toEpochMilli();}catch(Exception invalid){mark("missing_anchor");return null;}
        String cursor="";Set<String> seen=new HashSet<>();
        for(int page=0;page<2 && budget();page++) {
            JSONObject args=WechatWire.obj("chatId",id,"source","native","limit",1);if(!cursor.isEmpty())args.put("cursor",cursor);
            JSONObject response=read("wechat_get_messages",args);coverage(response);JSONArray rows=response.getJSONArray("items");
            if(rows.length()>1)throw new IOException("message limit");
            if(rows.length()==1) {
                JSONObject found=message(rows.getJSONObject(0),id);
                if(found==null || !anchor.getString("id").equals(found.optString("id")) || anchorTime!=found.optLong("time")) {
                    mark("latest_changed");return null;
                }
                Object unread=chat.opt("unreadCount");
                found.put("read",unread instanceof Number && ((Number)unread).longValue()>=0?((Number)unread).longValue()==0:JSONObject.NULL);
                return found;
            }
            cursor=next(response,seen);if(cursor.isEmpty())break;
        }
        mark("latest_unavailable");return null;
    }
    JSONObject recent(boolean waitingOnly)throws Exception {
        begin();String account=identity(false),cursor="";JSONArray items=new JSONArray();
        Set<String> cursors=new HashSet<>(),chats=new HashSet<>();int read=0;
        boolean stopped=false;
        for(int page=0;page<3 && budget(items.length()>0);page++) {
            JSONObject args=WechatWire.obj("limit",40,"includePreview",false);if(!cursor.isEmpty())args.put("cursor",cursor);
            JSONObject response;JSONArray rows;
            try{response=read("wechat_list_chats",args);coverage(response);rows=response.getJSONArray("items");if(rows.length()>40)throw new IOException("chat limit");}
            catch(IOException unavailable){readFailure(unavailable);break;}
            catch(JSONException invalid){mark("source_invalid");break;}
            for(int i=0;i<rows.length();i++) {
                JSONObject chat=rows.optJSONObject(i);if(chat==null){mark("chat_unverified");continue;}
                String id=WechatProjection.string(chat,"id"),kind=WechatProjection.string(chat,"kind").toLowerCase(Locale.ROOT);
                if(!directId(id) || Arrays.asList("group","system","official","public").contains(kind) || !chats.add(id))continue;
                if(!Arrays.asList("direct","private","single","individual","contact","friend","person","dm").contains(kind)
                        && !(kind.isEmpty() && id.startsWith("wxid_"))){mark("chat_kind_unknown");continue;}
                if(!chat.isNull("accountId") && !account.equals(WechatProjection.string(chat,"accountId"))){mark("chat_account_mismatch");continue;}
                if(read>=8){mark("chat_limit");stopped=true;break;}
                if(!budget(items.length()>0)){stopped=true;break;}
                JSONObject last;
                try{read++;last=latest(chat);}
                catch(IOException unavailable){readFailure(unavailable);stopped=true;break;}
                catch(JSONException invalid){mark("source_invalid");stopped=true;break;}
                if(last==null)continue;
                if(waitingOnly && !Boolean.FALSE.equals(last.opt("mine")))continue;
                String label=WechatProjection.string(chat,"displayName");if(label.isEmpty())label=id;
                items.put(WechatWire.obj("chatId",id,"label",label,"lastMessage",last));
                if(items.length()==3) {
                    if(i+1<rows.length() || !response.isNull("nextCursor"))mark("result_limit");
                    stopped=true;break;
                }
            }
            if(stopped)break;
            cursor=next(response,cursors);
            if(read>=8){if(!cursor.isEmpty() || rows.length()>8)mark("chat_limit");break;}
            if(cursor.isEmpty())break;
        }
        if(!cursor.isEmpty())mark("page_limit");
        List<JSONObject> sorted=new ArrayList<>();for(int i=0;i<items.length();i++)sorted.add(items.getJSONObject(i));
        Collections.sort(sorted,(a,b)->Long.compare(b.optJSONObject("lastMessage").optLong("time"),a.optJSONObject("lastMessage").optLong("time")));
        items=new JSONArray(sorted);
        StringBuilder display=new StringBuilder(partial && items.length()==0
                ?"这次未能确认"+(waitingOnly?"待回复会话":"最近会话")+"，查询未完成，可稍后重试。"
                :waitingOnly?"最近消息中有"+items.length()+"个会话等你回复。":"最近有"+items.length()+"个会话。");
        for(int i=0;i<Math.min(3,items.length());i++) {
            JSONObject item=items.getJSONObject(i),last=item.getJSONObject("lastMessage");String text=last.getString("text");
            if(text.codePointCount(0,text.length())>40)text=text.substring(0,text.offsetByCodePoints(0,40))+"…";
            display.append(i+1).append("、").append(item.getString("label")).append("：")
                    .append(Boolean.TRUE.equals(last.opt("mine"))?"我说，":last.isNull("mine")?"方向未确认，":"").append(text).append("。");
        }
        if(partial && items.length()>0)display.append("只查到部分结果。");
        return finish(account,WechatWire.obj("state",waitingOnly?"waiting_replies":"recent_chats","items",items,"display_text",display.toString()));
    }
    private void readFailure(IOException error)throws IOException {
        if(Thread.currentThread().isInterrupted()
                || error instanceof InterruptedIOException && !(error instanceof SocketTimeoutException)
                || error instanceof WechatWire.Problem && (((WechatWire.Problem)error).status==401 || ((WechatWire.Problem)error).status==403))throw error;
        mark(error instanceof SocketTimeoutException?"time_limit":"read_unavailable");
    }
    /** Continue the exact scan after a page or timeout; never mutate a committed scan on failure. */
    Page recentPage(boolean waitingOnly,Scan previous)throws Exception {
        return recentPage(waitingOnly,previous,3);
    }
    Page recentPage(boolean waitingOnly,Scan previous,int maximum)throws Exception {
        if(maximum<0||maximum>3)throw new IllegalArgumentException("page_limit");
        if(api.supportsInboxPage() || previous!=null && previous.remote)return aggregatePage(waitingOnly,previous,maximum);
        Scan scan=previous==null?new Scan(waitingOnly):new Scan(previous);
        if(scan.waitingOnly!=waitingOnly)throw new IllegalArgumentException("scan_mode_changed");
        begin();String account=identity(false);
        if(!scan.account.isEmpty() && !scan.account.equals(account))throw new IOException("account changed");
        scan.account=account;JSONArray items=new JSONArray();int pages=0,reads=0;
        for(String gap:scan.gaps)mark(gap);
        while(items.length()<maximum && scan.hasMore()) {
            if(!budget(items.length()>0))break;
            if(scan.seen.size()>=4096 || scan.visited.size()>=128){mark("scan_limit");break;}
            if(scan.index>=scan.rows.length()) {
                if(scan.loaded && scan.cursor.isEmpty()){scan.finished=true;break;}
                if(pages>=3){mark("page_limit");break;}
                JSONObject args=WechatWire.obj("limit",40,"includePreview",false);
                if(!scan.cursor.isEmpty())args.put("cursor",scan.cursor);
                try {
                    JSONObject page=read("wechat_list_chats",args);coverage(page);
                    JSONArray rows=page.getJSONArray("items");if(rows.length()>40)throw new IOException("chat limit");
                    scan.rows=new JSONArray(rows.toString());scan.index=0;scan.loaded=true;pages++;
                    scan.cursor=next(page,scan.visited);
                    if(scan.rows.length()==0 && scan.cursor.isEmpty()){scan.finished=true;break;}
                }catch(IOException unavailable){readFailure(unavailable);break;}
                catch(JSONException invalid){mark("source_invalid");break;}
                continue;
            }
            JSONObject chat=scan.rows.optJSONObject(scan.index);
            if(chat==null){mark("chat_unverified");scan.index++;continue;}
            String id=WechatProjection.string(chat,"id"),kind=WechatProjection.string(chat,"kind").toLowerCase(Locale.ROOT);
            if(!directId(id) || Arrays.asList("group","system","official","public").contains(kind) || scan.seen.contains(id)){scan.index++;continue;}
            if(!Arrays.asList("direct","private","single","individual","contact","friend","person","dm").contains(kind)
                    && !(kind.isEmpty()&&id.startsWith("wxid_"))){mark("chat_kind_unknown");scan.index++;continue;}
            if(!chat.isNull("accountId")&&!account.equals(WechatProjection.string(chat,"accountId"))){mark("chat_account_mismatch");scan.index++;continue;}
            if(reads>=8){mark("chat_limit");break;}
            JSONObject last;
            try{reads++;last=latest(chat);}
            catch(IOException unavailable){readFailure(unavailable);break;}
            catch(JSONException invalid){mark("source_invalid");break;}
            if(last==null && reasons.contains("time_limit"))break;
            scan.seen.add(id);scan.index++;
            if(last==null || waitingOnly&&!Boolean.FALSE.equals(last.opt("mine")))continue;
            String label=WechatProjection.string(chat,"displayName");if(label.isEmpty())label=id;
            items.put(WechatWire.obj("chatId",id,"label",label,"lastMessage",last));
        }
        if(scan.loaded && scan.index>=scan.rows.length() && scan.cursor.isEmpty())scan.finished=true;
        if(maximum==0 && scan.hasMore())mark("scan_limit");
        for(String reason:reasons)if(!Arrays.asList("time_limit","read_unavailable","page_limit","chat_limit","result_limit").contains(reason))scan.gaps.add(reason);
        boolean more=scan.hasMore()&&!reasons.contains("scan_limit");if(more)mark("result_limit");
        JSONObject answer=finish(account,WechatWire.obj("state",waitingOnly?"waiting_replies":"recent_chats","items",items,
                "has_more",more,"scan_complete",!more && scan.gaps.isEmpty()));
        return new Page(scan,answer);
    }
    /** One authenticated read RPC. Server verifies current identity before and after its native reads. */
    private Page aggregatePage(boolean waitingOnly,Scan previous,int maximum)throws Exception {
        Scan scan=previous==null?new Scan(waitingOnly):new Scan(previous);
        if(scan.waitingOnly!=waitingOnly || previous!=null&&!previous.remote)throw new IOException("aggregate_invalid");
        long available=api.remainingMillis()-250;
        if(available<1000)throw new SocketTimeoutException("voice_read_deadline");
        int limit=scan.finished?0:maximum;
        String mode=waitingOnly?"pending":"recent";
        JSONObject args=WechatWire.obj("mode",mode,"limit",limit,"budgetMs",Math.max(1000,Math.min(6000,available-1000)));
        if(!scan.cursor.isEmpty())args.put("cursor",scan.cursor);
        JSONObject response=api.tool("wechat_get_voice_inbox_page",args,Math.min(8000,available));
        if(response==null || !Boolean.TRUE.equals(response.opt("identityVerifiedBefore"))
                || !Boolean.TRUE.equals(response.opt("identityVerifiedAfter")))throw new IOException("account unavailable");
        String account=WechatProjection.string(response,"accountId");
        if(account.isEmpty()||account.length()>512)throw new IOException("account unavailable");
        if(!scan.account.isEmpty()&&!scan.account.equals(account))throw new IOException("account changed");
        if(!"native".equals(response.opt("source")) || !mode.equals(response.opt("mode"))
                || !(response.opt("partial") instanceof Boolean) || !(response.opt("scanComplete") instanceof Boolean)
                || !(response.opt("partialReasons") instanceof JSONArray) || !(response.opt("items") instanceof JSONArray)
                || !response.has("nextCursor") || !response.isNull("nextCursor")&&!(response.opt("nextCursor") instanceof String))
            throw new IOException("aggregate_invalid");
        String next=response.isNull("nextCursor")?"":response.getString("nextCursor");
        if(next.length()>8192 || !response.isNull("nextCursor")&&next.isEmpty())throw new IOException("aggregate_invalid");
        boolean incomplete=response.getBoolean("partial"),complete=response.getBoolean("scanComplete");
        if(limit>0 && (complete && (incomplete||!next.isEmpty()) || !next.isEmpty()&&!incomplete))throw new IOException("aggregate_invalid");
        JSONArray rows=response.getJSONArray("items"),items=new JSONArray();
        if(rows.length()>limit)throw new IOException("aggregate_invalid");
        Set<String> seen=new HashSet<>(scan.seen),pageReasons=new LinkedHashSet<>(scan.gaps);
        JSONArray rawReasons=response.getJSONArray("partialReasons");if(rawReasons.length()>32)throw new IOException("aggregate_invalid");
        for(int i=0;i<rawReasons.length();i++) {
            Object reason=rawReasons.opt(i);String fixed="budget_exhausted".equals(reason)?"time_limit":
                    reason instanceof String && Arrays.asList("source_partial","history_partial","message_unverified","direction_unknown",
                            "missing_anchor","latest_changed","latest_unavailable","invalid_cursor","page_limit","chat_limit","source_invalid",
                            "read_unavailable","time_limit","scan_limit","result_limit").contains(reason)?(String)reason:"source_partial";
            pageReasons.add(fixed);
        }
        for(int i=0;i<rows.length();i++) {
            JSONObject row=rows.optJSONObject(i),last=row==null?null:row.optJSONObject("lastMessage");
            String chat=row==null?"":WechatProjection.string(row,"chatId");
            if(row==null||last==null||!directId(chat)||!seen.add(chat)||!(row.opt("label") instanceof String)
                    ||!(last.opt("text") instanceof String)||!(last.opt("id") instanceof String)
                    ||WechatProjection.string(last,"id").isEmpty()||WechatProjection.string(last,"id").length()>512
                    ||!(last.opt("time") instanceof Integer)&&!(last.opt("time") instanceof Long)||last.getLong("time")<0
                    ||!(last.opt("mine") instanceof Boolean)||waitingOnly&&!Boolean.FALSE.equals(last.opt("mine"))
                    ||!last.has("read")||!last.isNull("read")&&!(last.opt("read") instanceof Boolean))throw new IOException("aggregate_invalid");
            String label=row.getString("label"),text=last.getString("text");
            if(label.length()>512||text.length()>4096)throw new IOException("aggregate_invalid");
            if(text.codePointCount(0,text.length())>400)text=text.substring(0,text.offsetByCodePoints(0,400))+"…";
            items.put(WechatWire.obj("chatId",chat,"label",label.isEmpty()?chat:label,"lastMessage",WechatWire.obj("id",last.getString("id"),
                    "text",text,"time",last.getLong("time"),"mine",last.getBoolean("mine"),"read",last.opt("read"),"sequence",0)));
        }
        if(limit>0 && !scan.cursor.isEmpty() && scan.cursor.equals(next) && rows.length()>0)throw new IOException("aggregate_invalid");
        scan.account=account;scan.remote=true;scan.loaded=true;
        if(limit==0) {
            if(!scan.finished)pageReasons.add("scan_limit");
        } else {
            scan.cursor=next;scan.finished=next.isEmpty();scan.seen.clear();scan.seen.addAll(seen);
            if(incomplete&&rawReasons.length()==0)pageReasons.add("source_partial");
            if(!complete&&next.isEmpty())pageReasons.add("source_partial");
        }
        scan.gaps.clear();for(String reason:pageReasons)if(!Arrays.asList("time_limit","read_unavailable","page_limit","chat_limit","result_limit").contains(reason))scan.gaps.add(reason);
        boolean more=!scan.finished&&!pageReasons.contains("scan_limit");
        if(more)pageReasons.add("result_limit");
        JSONObject answer=WechatWire.obj("state",waitingOnly?"waiting_replies":"recent_chats","items",items,
                "account_scope","stickos.wechat."+WechatWire.hash(WechatWire.RESOURCE+"\n"+account),"has_more",more,
                "scan_complete",scan.finished&&scan.gaps.isEmpty(),"partial",more||!pageReasons.isEmpty(),"partial_reasons",new JSONArray(pageReasons));
        return new Page(scan,answer);
    }
    JSONObject conversation(String chatId,String label)throws Exception {
        if(!contactId(chatId))throw new IllegalArgumentException("invalid direct chat");
        begin();String account=identity(false),cursor="";Set<String> cursors=new HashSet<>(),ids=new HashSet<>();List<JSONObject> rows=new ArrayList<>();
        for(int page=0;page<2 && budget();page++) {
            JSONObject args=WechatWire.obj("chatId",chatId,"source","native","limit",10);if(!cursor.isEmpty())args.put("cursor",cursor);
            JSONObject response=read("wechat_get_messages",args);coverage(response);JSONArray entries=response.getJSONArray("items");
            if(entries.length()>10)throw new IOException("message page limit");
            for(int i=0;i<entries.length();i++) {
                JSONObject parsed=message(entries.getJSONObject(i),chatId);
                if(parsed!=null && ids.add(parsed.getString("id")))rows.add(parsed.put("sequence",20-rows.size()));
            }
            cursor=next(response,cursors);if(cursor.isEmpty())break;
        }
        if(!cursor.isEmpty())mark("page_limit");
        Collections.sort(rows,(a,b)->Long.compare(b.optLong("time"),a.optLong("time")));
        if(label==null || label.isEmpty())label=chatId;
        StringBuilder display=new StringBuilder(label).append("最近的消息：");
        for(int i=0;i<Math.min(3,rows.size());i++) {
            JSONObject row=rows.get(i);Object mine=row.opt("mine");
            display.append(Boolean.TRUE.equals(mine)?"我说：":Boolean.FALSE.equals(mine)?"对方说：":"方向未确认：").append(row.getString("text")).append("。");
        }
        if(rows.isEmpty())display.append("没有查到可读取的消息。");
        if(partial)display.append("只查到部分结果。");
        return finish(account,WechatWire.obj("state","conversation_messages","chatId",chatId,"label",label,"items",new JSONArray(rows),
                "source_order_only",true,"display_text",display.toString()));
    }
    JSONObject contacts(String query)throws Exception {
        if(query==null || query.trim().isEmpty() || query.length()>128)throw new IllegalArgumentException("invalid query");
        if(api.supportsContactCandidates())return aggregateContacts(query);
        begin();String account=identity(false),cursor="";Set<String> cursors=new HashSet<>();JSONArray directory=new JSONArray();
        // Search the supplied name first, rather than silently restricting it to the first directory pages.
        String hint=WechatContactCandidates.numberHint(query);
        if(hint.isEmpty())hint=WechatContactCandidates.helperAlias(query)?"filehelper":query.trim();
        for(int page=0;page<3 && budget(directory.length()>0);page++) {
            JSONObject args=WechatWire.obj("limit",200);if(!cursor.isEmpty())args.put("cursor",cursor);
            if(!hint.isEmpty())args.put("query",hint);
            JSONObject response;
            try{response=read("wechat_search_contacts",args);}
            catch(IOException unavailable){readFailure(unavailable);break;}
            coverage(response);JSONArray entries=response.getJSONArray("items");
            if(entries.length()>200)throw new IOException("contact page limit");
            for(int i=0;i<entries.length();i++) {
                JSONObject contact=entries.getJSONObject(i);
                if(!contact.isNull("accountId") && !account.equals(WechatProjection.string(contact,"accountId"))){mark("contact_account_mismatch");continue;}
                directory.put(contact);
            }
            cursor=next(response,cursors);
            if(reasons.contains("invalid_cursor")||reasons.contains("contact_account_mismatch"))break;
            if(cursor.isEmpty()) {
                if(hint.isEmpty() || !candidates.rank(query,directory).isEmpty())break;
                if(page==2)mark("page_limit");
                hint="";cursors.clear();
            }
        }
        if(!cursor.isEmpty())mark("page_limit");
        List<JSONObject> matches=candidates.rank(query,directory);JSONArray items=new JSONArray();
        for(int i=0;i<Math.min(3,matches.size());i++)items.put(matches.get(i));
        if(matches.size()>3)mark("candidate_limit");
        StringBuilder display=new StringBuilder(items.length()==0?(partial?"联系人查询未完成，还不能判断有没有匹配。":"没有查到相近联系人。") :"请确认联系人：");
        for(int i=0;i<items.length();i++)display.append(i+1).append("、").append(items.getJSONObject(i).getString("label")).append("。");
        if(partial)display.append("联系人只查到部分。");
        return finish(account,WechatWire.obj("state","contact_candidates","query",query,"items",items,"confirmation_required",true,"display_text",display.toString()));
    }
    private JSONObject aggregateContacts(String query)throws Exception {
        long available=api.remainingMillis()-250;
        if(available<1000)throw new SocketTimeoutException("voice_read_deadline");
        JSONObject response=api.tool("wechat_get_voice_contact_candidates",WechatWire.obj("query",query,"limit",3,
                "budgetMs",Math.max(1000,Math.min(6000,available-1000))),Math.min(8000,available));
        String account=WechatProjection.string(response,"accountId");
        if(account.isEmpty()||account.length()>512||!Boolean.TRUE.equals(response.opt("identityVerifiedBefore"))
                ||!Boolean.TRUE.equals(response.opt("identityVerifiedAfter"))||!"native".equals(response.optString("source"))
                ||!query.equals(response.opt("query"))||!Boolean.TRUE.equals(response.opt("requiresSelection"))
                ||!(response.opt("partial") instanceof Boolean)||!(response.opt("scanComplete") instanceof Boolean)
                ||!(response.opt("partialReasons") instanceof JSONArray)||!(response.opt("items") instanceof JSONArray))throw new IOException("aggregate_invalid");
        boolean partial=response.getBoolean("partial"),complete=response.getBoolean("scanComplete");
        if(partial==complete)throw new IOException("aggregate_invalid");
        JSONArray rawReasons=response.getJSONArray("partialReasons"),safeReasons=new JSONArray();
        if(rawReasons.length()>16 || complete&&rawReasons.length()!=0)throw new IOException("aggregate_invalid");
        Set<String> safe=new LinkedHashSet<>();
        for(int i=0;i<rawReasons.length();i++) {
            Object value=rawReasons.get(i);if(!(value instanceof String))throw new IOException("aggregate_invalid");
            String reason=(String)value;
            safe.add("budget_exhausted".equals(reason)?"time_limit":Arrays.asList("source_partial","source_changed","source_invalid","scan_limit","candidate_limit","page_limit","read_unavailable","time_limit").contains(reason)?reason:"source_partial");
        }
        if(partial&&safe.isEmpty())safe.add("source_partial");
        for(String reason:safe)safeReasons.put(reason);
        List<JSONObject> items=candidates.verifiedServerRows(response.getJSONArray("items"),account);
        return WechatWire.obj("state","contact_candidates","query",query,"items",new JSONArray(items),"confirmation_required",true,
                "account_scope","stickos.wechat."+WechatWire.hash(WechatWire.RESOURCE+"\n"+account),
                "partial",partial,"partial_reasons",safeReasons,"scan_complete",complete);
    }
}
