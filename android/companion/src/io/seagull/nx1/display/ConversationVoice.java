package io.seagull.nx1.display;

import io.seagull.nx1.rayneobridge.TypedIntent;
import io.seagull.nx1.rayneobridge.VoiceIntent;
import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONObject;

/** Companion-owned conversation state. The model proposes text; only an explicit send invokes Sender. */
final class ConversationVoice {
    interface Sender {
        JSONObject direct(WechatConversationState.Submission submission) throws Exception;
        JSONObject original(WechatVoice.Command command, String id, String utterance) throws Exception;
    }
    private final WechatConversationState state;
    private WechatConversationState.SuggestionContext suggestionRequest;
    private String modelMode="";
    private WechatReadAdapter.Scan scan;
    private volatile JSONObject pagination;
    private volatile String scanAccount="";
    private volatile String pageDisplay="";
    private final List<int[]> shownPages=new ArrayList<>();
    private int shownPage=-1;
    private JSONObject scanCoverage;
    private volatile ConversationData data = new ConversationData("", "", new JSONArray(), false);
    private static final class ConversationData {
        final String account, chat;
        final JSONArray messages;
        final boolean partial;
        ConversationData(String account, String chat, JSONArray messages, boolean partial) {
            this.account=account; this.chat=chat; this.messages=messages; this.partial=partial;
        }
    }
    ConversationVoice() { this(new WechatConversationState()); }
    ConversationVoice(WechatConversationState state) { this.state=state; }

    /** Fast local snapshot: does not wait for the serialized execute/network operation. */
    JSONObject context() throws Exception {
        WechatConversationState.View view=state.view();
        JSONArray candidates=new JSONArray(),suggestions=new JSONArray(),messages=new JSONArray();
        for(int i=view.pageStart;i<Math.min(view.pageEnd,view.pageStart+3);i++)candidates.put(row(view.candidates.get(i),i+1));
        for(String suggestion:view.suggestions)suggestions.put(suggestion);
        ConversationData current=data;
        if(view.selected!=null && view.account.equals(current.account) && view.selected.peer.equals(current.chat)) {
            for(int i=0;i<Math.min(10,current.messages.length());i++)messages.put(current.messages.getJSONObject(i));
        }
        JSONObject answer=WechatWire.obj("revision",view.revision,"stage",view.stage.name(),"account_scope",view.account,
                "candidates",candidates,"selected",view.selected==null?JSONObject.NULL:row(view.selected,0),
                "recipient_query",view.recipientQuery,"draft",view.draft,"suggestions",suggestions,"messages",messages,
                "partial",view.account.equals(current.account) && current.partial
                        && (current.chat.isEmpty() || view.selected!=null && view.selected.peer.equals(current.chat)));
        JSONObject currentPage=pagination;
        if(currentPage!=null && !view.account.isEmpty() && view.account.equals(scanAccount))
            answer.put("pagination",new JSONObject(currentPage.toString()));
        while(answer.toString().length()>15500 && messages.length()>0)messages.remove(messages.length()-1);
        for(int i=0;answer.toString().length()>15500 && i<candidates.length();i++)candidates.getJSONObject(i).remove("text");
        if(answer.toString().length()>15500 && answer.optJSONObject("selected")!=null)answer.getJSONObject("selected").remove("text");
        if(answer.toString().length()>16000)throw new IOException("conversation_context_too_large");
        return answer;
    }
    synchronized void reset() { state.reset(); suggestionRequest=null; modelMode=""; clearPages(); data=new ConversationData("","",new JSONArray(),false); }
    private void clearPages() {scan=null;pagination=null;scanAccount="";pageDisplay="";shownPages.clear();shownPage=-1;scanCoverage=null;}

    synchronized JSONObject execute(String utterance, TypedIntent intent, String callId, long expectedRevision,
            WechatWire.Read api, Sender sender) throws Exception {
        WechatConversationState.View before=state.view();
        if(before.account.isEmpty()) {
            suggestionRequest=null; modelMode=""; clearPages();data=new ConversationData("","",new JSONArray(),false);
        }
        if(expectedRevision!=before.revision)return result("context_stale","会话已经变化，请重新查看当前草稿。",callId);
        if(intent==null || !VoiceIntent.isConversation(intent) && !VoiceIntent.WECHAT_SEND.equals(intent.action))
            throw new IllegalArgumentException("invalid_conversation_intent");
        JSONObject command=new JSONObject(VoiceIntent.encode(intent));
        String action=intent.action;
        if(VoiceIntent.WECHAT_SEND.equals(action) && !WechatSendEvidence.full(utterance,intent)
                || "wechat_send_draft".equals(action) && !WechatSendEvidence.draft(utterance))
            return result("not_sent","这句的发送要求没能确认，消息未发出。",callId).put("sent",false);
        if("wechat_repeat".equals(action)) {
            String actualAccount=before.account.isEmpty()?"":account(api);
            WechatConversationState.View current=state.view();
            if(current.revision!=before.revision)return result("context_stale","会话已经变化，请重新查看当前列表或草稿。",callId);
            if(!before.account.isEmpty() && !before.account.equals(actualAccount)) {
                reset(); return result("account_changed","微信账号已变化，旧会话和草稿已清除。",callId);
            }
            return result("repeat",describe(current),callId);
        }
        if("wechat_cancel".equals(action)) {
            state.cancel(); suggestionRequest=null; modelMode="";
            boolean cancelled=state.view().submission==null;
            return result(cancelled?"cancelled":"repeat",cancelled?"已取消这份草稿。":"这条已提交，不能在本机撤回；没有再次发送。",callId);
        }
        if("wechat_recent".equals(action)||"wechat_pending".equals(action)||"wechat_next_page".equals(action)||"wechat_previous_page".equals(action)) {
            boolean previous="wechat_previous_page".equals(action);
            boolean continuation="wechat_next_page".equals(action)||previous;
            if(continuation && (scan==null || !before.account.equals(scanAccount)))
                return result("session_expired","请先查看最近微信或待回复，再翻页。",callId);
            if(continuation && (before.selected!=null || !before.draft.isEmpty() || before.submission!=null || !before.recipientQuery.isEmpty()))
                return result("selection_required","当前已有选中的会话或草稿，请先取消当前选择，再翻页。",callId);
            WechatReadAdapter.Page page;
            boolean cached=continuation && (previous || shownPage+1<shownPages.size());
            try {page=new WechatReadAdapter(api).recentPage(continuation?scan.waitingOnly:"wechat_pending".equals(action),continuation?scan:null,
                    cached?0:continuation?Math.min(3,300-before.candidates.size()):3);}
            catch(IOException error){
                if("voice_inbox_cursor_expired".equals(error.getMessage())||"voice_inbox_invalid_cursor".equals(error.getMessage())) {
                    reset();return result("session_expired","微信分页已失效，请重新查看最新微信或待回复。",callId);
                }
                if("account changed".equals(error.getMessage()))reset();throw error;
            }
            JSONObject read=page.answer;
            if(cached) {
                if(!before.account.equals(read.getString("account_scope"))) {reset();return result("account_changed","微信账号已变化，旧会话已清除。",callId);}
                int target=previous?Math.max(0,shownPage-1):shownPage+1;
                if(shownPages.isEmpty())return result("repeat","本轮还没有已显示的页面，可以说下一页继续查。",callId);
                int[] range=shownPages.get(target);
                if(!state.showPage(before.account,before.revision,range[0],range[1]))
                    return result("context_stale","会话已变化，未显示旧页面。",callId);
                boolean atFirst=previous && shownPage==0;shownPage=target;
                WechatConversationState.View view=state.view();JSONObject shown=pageCoverage(view);
                data=new ConversationData(scanAccount,"",new JSONArray(),shown.optBoolean("partial"));
                pageDisplay=pageText(view,range[1]-range[0],true,shown,atFirst?"已经是第一页。":"");
                return pageResult(shown,callId);
            }
            List<ReplyInbox.Message> rows=rows(read.getJSONArray("items"),false);
            if(continuation) {
                if(!state.appendPage(read.getString("account_scope"),before.revision,rows))
                    return result("context_stale","会话已变化，本页未替换当前列表。",callId);
            } else {state.load(read.getString("account_scope"),rows,false);shownPages.clear();shownPage=-1;}
            scan=page.scan;scanAccount=read.getString("account_scope");
            WechatConversationState.View view=state.view();
            if(view.pageEnd>view.pageStart && (!continuation || view.candidates.size()>before.candidates.size())) {
                shownPages.add(new int[]{view.pageStart,view.pageEnd});shownPage=shownPages.size()-1;
            }
            scanCoverage=new JSONObject(read.toString());scanCoverage.remove("items");
            JSONObject shown=pageCoverage(view);
            boolean partial=read.optBoolean("partial")||read.getJSONArray("items").length()>3;
            suggestionRequest=null; modelMode=""; data=new ConversationData(read.getString("account_scope"),"",new JSONArray(),partial);
            pageDisplay=pageText(view,rows.size(),continuation,shown);
            return pageResult(shown,callId);
        }
        if("wechat_find".equals(action))return find(before.account,span(utterance,command.getJSONObject("query_span")),callId,api);
        if("wechat_find_similar".equals(action)) {
            if(before.recipientQuery.isEmpty())return result("selection_required","请先说要找谁。",callId);
            return find(before.account,before.recipientQuery,callId,api);
        }
        String account=account(api);
        if(VoiceIntent.WECHAT_SEND.equals(action)) {
            // A new complete send command replaces the old conversational draft, even for the same account.
            reset();
            WechatVoice.Command send=new WechatVoice.Command(intent.recipient.text,intent.body.text);
            JSONObject receipt=sender.original(send,callId,utterance);
            String status=receipt.optString("state");
            if("recipient_not_found".equals(status)||"recipient_ambiguous".equals(status)||"contacts_incomplete".equals(status)) {
                if(!state.pendingSend(account,send.recipient,send.text))
                    return result("selection_required","收件人还没确认，正文没能存为草稿。请重新口述。",callId);
                suggestionRequest=null; modelMode="";
                try { return find(account,send.recipient,callId,api); }
                catch(Exception unavailable) { return result("contact_candidates","收件人尚未确认，正文已保留。可以说找类似的联系人。",callId); }
            }
            return receipt(receipt,callId,null);
        }
        if(!before.account.isEmpty() && !before.account.equals(account)) {
            reset(); return result("account_changed","微信账号已变化，旧会话和草稿已清除。",callId);
        }
        if(before.account.isEmpty())return result("session_expired","这轮会话已结束，请先查看最近微信或找联系人。",callId);
        if("wechat_select".equals(action)) {
            int number=command.getInt("number");
            if(before.selected!=null) {
                if(!state.choose(number))return result("choice_invalid","当前没有这个建议编号。可以说自己口述。",callId);
                suggestionRequest=null; modelMode="";
                return result(number==3?"dictating":"draft",describe(state.view()),callId);
            }
            if(!state.selectConversation(number))return result("choice_invalid","没有这个联系人编号，请选择当前列表中的编号。",callId);
            if(!state.view().draft.isEmpty())return result("draft",describe(state.view()),callId);
            if(!before.recipientQuery.isEmpty()) {
                suggestionRequest=null;modelMode="";
                return result("selected","已选"+shortText(state.view().selected.label,24)+"。可以说正文，或让我查看消息拟回复；明确说发送才会发出。",callId);
            }
            return selected(callId,api);
        }
        if("wechat_reply_suggest".equals(action))return selected(callId,api);
        if("wechat_revise_request".equals(action)) {
            if(before.selected==null || before.draft.isEmpty() || before.submission!=null)
                return result("selection_required","请先选联系人并写好草稿，再说要怎样修改。",callId);
            suggestionRequest=state.suggestionContext();modelMode="revise";
            return result("draft","正在按你的要求修改，原稿仍保留。",callId).put("needs_model",true).put("model_mode","revise");
        }
        if("wechat_reply_options".equals(action)) {
            if("revise".equals(modelMode))return result("model_context_stale","这轮正在修改原稿，未用建议替换。",callId);
            JSONArray replies=command.getJSONArray("replies");
            // Direct options are accepted only for a selected context with messages or an outstanding model request.
            if(suggestionRequest==null && before.selected!=null && !data.chat.isEmpty()
                    && data.account.equals(before.account) && data.chat.equals(before.selected.peer))suggestionRequest=state.suggestionContext();
            if(!state.setSuggestions(suggestionRequest,replies.getString(0),replies.getString(1)))
                return result("model_context_stale","这两条建议已过期，请重新生成。",callId);
            suggestionRequest=null; modelMode="";
            return result("reply_options",describe(state.view()),callId);
        }
        if("wechat_dictate_mode".equals(action)) {
            if(!state.choose(3))return result("selection_required","请先选一个联系人。",callId);
            suggestionRequest=null; modelMode=""; return result("dictating","请说正文；说完后还可以修改，明确说发送才会发出。",callId);
        }
        if("wechat_dictate".equals(action)||"wechat_revise".equals(action)) {
            if("wechat_revise".equals(action) && (!"revise".equals(modelMode) || suggestionRequest==null
                    || suggestionRequest.revision!=before.revision || before.selected==null
                    || !suggestionRequest.account.equals(before.account) || !suggestionRequest.chatId.equals(before.selected.peer)))
                return result("model_context_stale","这份改稿已过期，原草稿未变。",callId);
            String text="wechat_dictate".equals(action)?span(utterance,command.getJSONObject("body_span")):command.getString("draft_text");
            if(!state.replaceDraft(text))return result("selection_required","请先选联系人或重新开始草稿。",callId);
            suggestionRequest=null; modelMode=""; return result("draft",describe(state.view()),callId);
        }
        if("wechat_send_draft".equals(action)) {
            WechatConversationState.Submission send=state.submitExplicit();
            if(send==null)return result("selection_required",before.submission==null?"当前没有可发送的完整草稿。":"这条已经提交，没有重复发送。",callId);
            suggestionRequest=null; modelMode="";
            JSONObject sent;
            try { sent=sender.direct(send); }
            catch(Exception uncertain) { sent=WechatVoiceStore.outcome("unconfirmed",null,send.requestId,send.chatId,"",false).put("storage_persisted",false); }
            Object flag=sent.opt("sent");state.recordReceipt(send.requestId,flag instanceof Boolean?(Boolean)flag:null);
            return receipt(sent,callId,send.requestId);
        }
        throw new IllegalArgumentException("unknown_conversation_action");
    }

    private JSONObject selected(String callId,WechatWire.Read api)throws Exception {
        WechatConversationState.View view=state.view();
        if(view.selected==null || view.submission!=null)return result("selection_required","请先选择要回复的联系人。",callId);
        JSONObject read=new WechatReadAdapter(api).conversation(view.selected.peer,view.selected.label);
        if(!view.account.equals(read.getString("account_scope"))) {reset();return result("account_changed","微信账号已变化，旧草稿已清除。",callId);}
        data=new ConversationData(view.account,view.selected.peer,read.getJSONArray("items"),read.optBoolean("partial"));
        suggestionRequest=state.suggestionContext();
        modelMode="reply";
        return result("selected","已选"+shortText(view.selected.label,24)+"，正在准备两条回复建议。"+(read.optBoolean("partial")?"消息只查到部分。":""),callId)
                .put("needs_model",true);
    }
    private JSONObject find(String account,String query,String callId,WechatWire.Read api)throws Exception {
        WechatConversationState.View view=state.view();
        JSONObject read=new WechatReadAdapter(api).contacts(query);
        if(view.revision!=state.view().revision)return result("context_stale","会话已经变化，请重新找联系人。",callId);
        if(!account.isEmpty()&&!account.equals(read.getString("account_scope"))) {reset();return result("account_changed","微信账号已变化，请重新找联系人。",callId);}
        account=read.getString("account_scope");
        List<ReplyInbox.Message> contacts=rows(read.getJSONArray("items"),true);
        if(!view.draft.isEmpty() && view.submission==null) {
            if(!state.pendingSend(account,query,view.draft) || !state.setContactCandidates(account,state.view().revision,contacts))
                return result("context_stale","这份草稿已过期，请重新口述。",callId);
        } else state.loadContacts(account,query,contacts);
        suggestionRequest=null; modelMode=""; clearPages();data=new ConversationData(account,"",new JSONArray(),read.optBoolean("partial"));
        String failure=read.getJSONArray("partial_reasons").toString();
        return result("contact_candidates",listText(state.view(),read.optBoolean("partial"),true),callId)
                .put("partial",read.optBoolean("partial")).put("partial_reasons",read.getJSONArray("partial_reasons"))
                .put("failure_code",failure.contains("time_limit")?"budget_exhausted":failure.contains("read_unavailable")?"transport_io":"");
    }
    private JSONObject receipt(JSONObject sent,String callId,String submissionKey)throws Exception {
        JSONObject out=new JSONObject(sent.toString()).put("idempotencyKey",callId).put("context",context());
        if(submissionKey!=null)out.put("submissionKey",submissionKey);
        out.put("display_text",shortText(out.optString("display_text","发送结果尚未确认，没有重复发送。"),160));
        return out;
    }
    private JSONObject result(String status,String display,String id)throws Exception {
        return WechatWire.obj("state",status,"display_text",shortText(display,160),"idempotencyKey",id,
                "sent",JSONObject.NULL,"chatId","","approvalId","","context",context());
    }
    private JSONObject pageCoverage(WechatConversationState.View view)throws Exception {
        JSONObject shown=new JSONObject(scanCoverage.toString());
        boolean historyAhead=shownPage+1<shownPages.size();
        shown.put("has_more",historyAhead||shown.getBoolean("has_more"));
        shown.put("partial",historyAhead||shown.optBoolean("partial"));
        pagination=WechatWire.obj("mode",scan.waitingOnly?"pending":"recent","has_more",shown.getBoolean("has_more"),
                "scan_complete",shown.getBoolean("scan_complete"),"shown_count",view.candidates.size(),
                "page_start",view.pageEnd>view.pageStart?view.pageStart+1:0,"page_end",view.pageEnd,
                "has_previous",shownPage>0,"page_number",shownPage+1,"loaded_pages",shownPages.size());
        return shown;
    }
    private JSONObject pageResult(JSONObject shown,String callId)throws Exception {
        return result(shown.getString("state"),pageDisplay,callId).put("partial",shown.optBoolean("partial"))
                .put("partial_reasons",shown.getJSONArray("partial_reasons"))
                .put("failure_code",shown.getJSONArray("partial_reasons").toString().contains("scan_limit")?"scan_limit":
                        shown.getJSONArray("partial_reasons").toString().contains("time_limit")?"budget_exhausted":"");
    }
    private static String account(WechatWire.Read api)throws Exception {
        JSONObject status=api.tool("wechat_get_connection_status",new JSONObject());
        String account=WechatProjection.string(status,"accountId");
        if(!Boolean.TRUE.equals(status.opt("authenticated"))||!Boolean.TRUE.equals(status.opt("identityVerified"))
                ||!"online".equals(status.optString("state"))||account.isEmpty())throw new IOException("account_unavailable");
        return "stickos.wechat."+WechatWire.hash(WechatWire.RESOURCE+"\n"+account);
    }
    private static List<ReplyInbox.Message> rows(JSONArray rows,boolean contacts)throws Exception {
        List<ReplyInbox.Message> out=new ArrayList<>();
        for(int i=0;i<Math.min(3,rows.length());i++) {
            JSONObject row=rows.getJSONObject(i);String chat=row.getString("chatId");
            if(!(contacts?WechatReadAdapter.contactId(chat):WechatReadAdapter.directId(chat)))continue;
            JSONObject last=contacts?new JSONObject():row.getJSONObject("lastMessage");
            // Unknown direction must never become a made-up incoming message in the boolean draft model.
            if(!contacts && !(last.opt("mine") instanceof Boolean))continue;
            out.add(new ReplyInbox.Message(chat,row.getString("label"),last.optString("text",""),
                    contacts?3-i:last.optLong("time"),last.optLong("sequence"),Boolean.TRUE.equals(last.opt("mine")),Boolean.TRUE.equals(last.opt("read"))));
        }
        return out;
    }
    private static JSONObject row(ReplyInbox.Message item,int number)throws Exception {
        return WechatWire.obj("number",number,"chatId",item.peer,"label",shortText(item.label,80),
                "text",shortText(item.text,160),"time",item.time,"mine",item.mine,"read",item.read);
    }
    private static String span(String raw,JSONObject value)throws Exception {
        int start=value.getInt("start_cp"),end=value.getInt("end_cp");
        return raw.substring(raw.offsetByCodePoints(0,start),raw.offsetByCodePoints(0,end));
    }
    private static String listText(WechatConversationState.View view,boolean partial,boolean contacts) {
        StringBuilder out=new StringBuilder(view.candidates.isEmpty()
                ?contacts?(partial?"联系人查询未完成，请稍后再试。":"没找到相近联系人，可以说备注或末尾数字。")
                         :partial?"这次未能确认会话，查询未完成，可稍后重试。":"本次没有查到可显示的会话。"
                :contacts?"请核对联系人，选编号：":"请选择会话：");
        for(int i=view.pageStart;i<Math.min(view.pageEnd,view.pageStart+3);i++) {
            ReplyInbox.Message row=view.candidates.get(i);
            out.append(i+1).append("、").append(shortText(row.label,16));
            if(!contacts)out.append("：").append(row.mine?"我说，":"").append(shortText(row.text,22));
            out.append("。");
        }
        if(!view.draft.isEmpty())out.append(view.candidates.isEmpty()?"正文已保留，尚未发送。":"正文已保留，选编号不会发送。");
        if(partial && !view.candidates.isEmpty())out.append("只显示部分结果。");
        return out.toString();
    }
    private static String pageText(WechatConversationState.View view,int added,boolean continuation,JSONObject read)throws Exception {
        return pageText(view,added,continuation,read,"");
    }
    private static String pageText(WechatConversationState.View view,int added,boolean continuation,JSONObject read,String prefix)throws Exception {
        boolean more=read.getBoolean("has_more"),complete=read.getBoolean("scan_complete");
        boolean limited=read.getJSONArray("partial_reasons").toString().contains("scan_limit");
        if(limited && added==0)
            return "达到本轮读取上限，仍不能判断是否查完。已显示的编号仍可选择，请重新查询最新列表。";
        String suffix=limited?"达到本轮读取上限，已显示页仍可前后翻。":more?"只显示部分结果。说下一页继续查。":complete?"本次范围已查完。":"仍有内容未能核对，请重新查询。";
        if(added==0) {
            String empty=more?"本轮暂未确认更多会话，查询未完成。":complete?
                    (continuation?"本次范围没有更多可显示的会话。":"本次没有查到可显示的会话。"):
                    "本轮暂未确认更多会话，查询未完成。";
            return empty+suffix;
        }
        StringBuilder out=new StringBuilder(prefix+"请选择会话：");
        for(int i=view.pageStart;i<Math.min(view.pageEnd,view.pageStart+3);i++) {
            ReplyInbox.Message row=view.candidates.get(i);
            out.append(i+1).append("、").append(shortText(row.label,12)).append("：")
                    .append(row.mine?"我说，":"").append(shortText(row.text,20)).append("。");
        }
        return shortText(out.toString(),160-suffix.length())+suffix;
    }
    private String describe(WechatConversationState.View view) {
        if(view.submission!=null) {
            if(view.stage==WechatConversationState.Stage.SENT)return "这条微信已确认发出，没有重复发送。";
            if(view.stage==WechatConversationState.Stage.NOT_SENT)return "这条微信未发出，没有自动重发。";
            return "这条微信是否发出还未确认，没有重复发送。";
        }
        if(view.selected==null) {
            if(view.account.equals(scanAccount)&&!pageDisplay.isEmpty())return pageDisplay;
            ConversationData current=data;
            boolean partial=!view.account.isEmpty() && view.account.equals(current.account) && current.chat.isEmpty() && current.partial;
            return listText(view,partial,!view.recipientQuery.isEmpty());
        }
        if(view.stage==WechatConversationState.Stage.DICTATING)return "请说正文，还可以继续修改。明确说发送才会发出。";
        if(view.stage==WechatConversationState.Stage.SUGGESTIONS && view.suggestions.size()==2)
            return "1、"+shortText(view.suggestions.get(0),52)+" 2、"+shortText(view.suggestions.get(1),52)+" 3、自己口述。选编号不会发送。";
        if(!view.draft.isEmpty())return "给"+shortText(view.selected.label,20)+"的草稿："+shortText(view.draft,100)+"。可以继续修改，明确说发送才发。";
        return "已选"+shortText(view.selected.label,24)+"，可以生成建议或自己口述。";
    }
    static String shortText(String text,int maximum) {
        if(text==null)return "";
        if(text.length()<=maximum)return text;
        int end=maximum-1;if(end>0 && Character.isHighSurrogate(text.charAt(end-1)))end--;
        return text.substring(0,end)+"…";
    }
}
