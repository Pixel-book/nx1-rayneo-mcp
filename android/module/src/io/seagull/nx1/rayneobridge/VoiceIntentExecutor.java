package io.seagull.nx1.rayneobridge;

import android.content.Context;
import org.json.JSONObject;
import android.os.SystemClock;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

/** Typed, fixed operations. Model output cannot supply tool names, endpoints or grants. */
final class VoiceIntentExecutor {
    interface Guard { boolean active(); void model(OfficialAskAiBridge.Handle handle); }
    static JSONObject execute(Context context,String sid,String dialog,int round,String raw,
                              TypedIntent intent,long deadline)throws Exception {
        return execute(context,sid,dialog,round,raw,intent,-1,deadline);
    }
    static JSONObject execute(Context context,String sid,String dialog,int round,String raw,
                              TypedIntent intent,long revision,long deadline)throws Exception {
        return execute(context,sid,dialog,round,raw,intent,revision,deadline,null);
    }
    static JSONObject execute(Context context,String sid,String dialog,int round,String raw,
                              TypedIntent intent,long revision,long deadline,Guard guard)throws Exception {
        String id=WechatVoiceClient.requestId(sid,dialog,round,raw);
        if (intent==null || !VoiceIntent.validateAsr(raw).equals(intent.asrSha256))
            throw new IllegalArgumentException("source_mismatch");
        if("wechat_reply_options".equals(intent.action) || "wechat_revise".equals(intent.action))
            return result(id,"invalid_model_phase","请先选择会话生成建议，或说明要怎样改草稿。");
        if(VoiceIntent.WECHAT_SEND.equals(intent.action) && !WechatSendEvidence.full(raw,intent)
                || "wechat_send_draft".equals(intent.action) && !WechatSendEvidence.draft(raw))
            return result(id,"clarify","这句没有明确发送要求。你要查看最近微信、待回复，还是翻页？");
        if(VoiceIntent.isConversation(intent) || VoiceIntent.WECHAT_SEND.equals(intent.action)) {
            if(guard!=null && !guard.active())return result(id,"conversation_cancelled","这轮操作已结束，没有继续提交。");
            JSONObject reply=WechatVoiceClient.executeConversation(context,sid,dialog,round,raw,intent,revision,deadline);
            if(reply!=null && Boolean.TRUE.equals(reply.opt("needs_model")))
                return suggestions(context,sid,dialog,round,raw,deadline,reply,guard);
            return reply;
        }
        switch (intent.action) {
        case VoiceIntent.WECHAT_STATUS:
            JSONObject connection=WechatVoiceClient.connection(context,deadline);
            String state=connection.optString("state", "unknown");
            String text="暂时没查到微信连接状态。";
            if ("authorization_required".equals(state)) text="手机扩展还没获得微信授权，暂时不能查询连接或发送。";
            else if ("online".equals(state) && Boolean.TRUE.equals(connection.opt("authenticated"))
                    && Boolean.TRUE.equals(connection.opt("identity_verified"))) text="微信已连接，账号身份已核对。";
            else if ("offline".equals(state)) text="微信当前离线。";
            return result(id,"wechat_status",text);
        case VoiceIntent.SCHOOL_NEXT_CLASS:
            try {
                JSONObject school=SchoolVoiceClient.query(context,deadline);
                String answer=school.getString("display_text");
                if (answer.length()>160) return result(id,"school_text_too_long","课表结果过长，请在手机查看。");
                return result(id,"school_result",answer).put("query_receipt",school.getString("query_receipt"));
            } catch (Exception unavailable) { return result(id,"school_unavailable","暂时没查到万事屋课表，不能判断下节课。"); }
        case VoiceIntent.CLARIFY:
            String clarification="你要查看最近微信、待回复，还是翻到上一页或下一页？";
            if("multiple_actions".equals(intent.reason)) clarification="请先选一个操作：查看最近微信、待回复、翻页或拟回复。";
            else if(WechatSendEvidence.request(raw)) {
                if("missing_recipient".equals(intent.reason)) clarification="这次要发给谁？请说联系人，或选择已经显示的会话编号。";
                else if("missing_body".equals(intent.reason)) clarification="这次要发送什么内容？请说完整正文。";
                else clarification="这次发送还没确定。请说明收件人和正文；要查询消息也可以直接说。";
            }
            return result(id,"clarify",clarification);
        default: throw new IllegalArgumentException("unsupported_intent");
        }
    }
    private static JSONObject suggestions(Context context,String sid,String dialog,int round,String raw,long deadline,JSONObject selected,Guard guard)throws Exception {
        final boolean revise="revise".equals(selected.optString("model_mode"));
        JSONObject snapshot=selected.optJSONObject("context");
        OfficialAskAiBridge bridge=OfficialSemanticRuntime.bridge();
        if(snapshot==null || bridge==null || guard!=null&&!guard.active() || deadline-SystemClock.elapsedRealtime()<2200) return noSuggestions(selected);
        long modelDeadline=Math.min(deadline-1200,SystemClock.elapsedRealtime()+8000);
        CountDownLatch done=new CountDownLatch(1);
        AtomicReference<OfficialAskAiBridge.Result> value=new AtomicReference<>();
        String id=WechatVoiceClient.requestId(sid,dialog,round+(revise?"-revise":"-reply-options"),raw);
        OfficialAskAiBridge.Callback callback=r->{value.set(r);done.countDown();};
        OfficialAskAiBridge.Handle handle=revise?bridge.inferRevision(raw,id,modelDeadline,snapshot.toString(),callback)
                :bridge.inferReplyOptions(raw,id,modelDeadline,snapshot.toString(),callback);
        if(guard!=null)guard.model(handle);
        try {
            if(!done.await(Math.max(1,modelDeadline-SystemClock.elapsedRealtime()),TimeUnit.MILLISECONDS))return noSuggestions(selected);
            OfficialAskAiBridge.Result r=value.get();
            if(r==null || r.errorCode!=null || !id.equals(r.requestId) || r.intent==null
                    || !(revise?"wechat_revise":"wechat_reply_options").equals(r.intent.action)
                    || !VoiceIntent.validateAsr(raw).equals(r.intent.asrSha256))return noSuggestions(selected);
            if(guard!=null && !guard.active() || deadline-SystemClock.elapsedRealtime()<1000)return noSuggestions(selected);
            return WechatVoiceClient.executeConversation(context,sid,dialog,round,raw,r.intent,snapshot.optLong("revision",-1),deadline);
        } finally {handle.cancel();}
    }
    private static JSONObject noSuggestions(JSONObject selected)throws Exception {
        return new JSONObject(selected.toString()).put("needs_model",false).put("state","suggestions_unavailable")
                .put("display_text","revise".equals(selected.optString("model_mode"))
                        ?"草稿暂未改好，原稿还在，可以再说一次修改要求。":"消息已查到，回复建议暂未生成。可以说再拟两条。");
    }
    private static JSONObject result(String id,String state,String text)throws Exception {
        return new JSONObject().put("idempotencyKey",id).put("state",state).put("sent",JSONObject.NULL)
                .put("display_text",text).put("chatId","").put("approvalId","");
    }
}
