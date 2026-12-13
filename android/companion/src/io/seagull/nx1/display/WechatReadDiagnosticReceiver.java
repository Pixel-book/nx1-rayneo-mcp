package io.seagull.nx1.display;

import android.content.*;
import android.os.SystemClock;
import android.util.Base64;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.*;
import io.seagull.nx1.rayneobridge.VoiceIntent;

/** DUMP-gated local test: fixed read-only calls under this extension's existing voice grant. */
public final class WechatReadDiagnosticReceiver extends BroadcastReceiver {
    private static final AtomicBoolean RUNNING=new AtomicBoolean();
    private static final ConversationVoice PROBE=new ConversationVoice(new WechatConversationState(SystemClock::elapsedRealtime,WechatConversationState.DEFAULT_TTL_MS));
    private static final Set<String> PUBLISHED=new HashSet<>();
    private static final String DRAFT_FIXTURE="雷鸟 iO 联系人草稿测试，仅保存在本机，不发送。";
    @Override public void onReceive(Context context,Intent intent) {
        if(!"io.seagull.nx1.display.WECHAT_READ_DIAGNOSTIC".equals(intent.getAction())||!isOrderedBroadcast())return;
        String mode=intent.getStringExtra("mode");
        if(!Arrays.asList("study_policy","last","recent","pending","next","previous","contacts","contact_filehelper","select_first","draft_fixture").contains(mode)){setResultCode(1);setResultData("invalid_mode");return;}
        if("study_policy".equals(mode)) {
            try {
                JSONObject denied=WechatVoice.executeDirect((name,args)->{throw new AssertionError("network_forbidden");},
                        "wxid_local_fixture","本机样例","仅本机验证","study-policy-fixture",true);
                boolean blocked=false;
                try { WechatWire.requireReadOnlyRpc(new JSONObject().put("jsonrpc","2.0").put("method","tools/call")
                        .put("params",new JSONObject().put("name","wechat_send_message").put("arguments",new JSONObject())).toString()); }
                catch(java.io.IOException expected) { blocked=true; }
                setResultData(encode(new JSONObject().put("study_build","0.5.3").put("send_enabled",WechatWritePolicy.SEND_ENABLED)
                        .put("direct_state",denied.getString("state")).put("sent",denied.getBoolean("sent"))
                        .put("transport_send_blocked",blocked).put("voice_grant_present",WechatInbox.voice(context).isAuthorized())
                        .put("new_authorization_read_only",!WechatWire.VOICE_SCOPE.contains("wechat:send"))
                        .put("network_calls",0)));setResultCode(0);
            } catch(Exception error) {setResultCode(1);setResultData("study_policy_failed");}
            return;
        }
        if("last".equals(mode)) {
            try{setResultData(encode(WechatReadDiagnostics.snapshot()));setResultCode(0);}
            catch(Exception error){setResultCode(1);setResultData("diagnostic_unavailable");}return;
        }
        int budget=intent.getIntExtra("budget_ms",12000);
        if(budget<3000||budget>18000){setResultCode(1);setResultData("invalid_budget");return;}
        String query=intent.getStringExtra("query");
        if("contacts".equals(mode)&&(query==null||query.trim().isEmpty()||query.length()>128||query.indexOf('\0')>=0)){
            setResultCode(1);setResultData("invalid_query");return;
        }
        if(!RUNNING.compareAndSet(false,true)){setResultCode(1);setResultData("diagnostic_busy");return;}
        PendingResult pending=goAsync();
        new Thread(()->{
            WechatReadDiagnostics.begin(mode,"");String state="unknown";
            try {
                WechatInbox inbox=WechatInbox.voice(context);
                if(!inbox.isAuthorized()){PROBE.reset();PUBLISHED.clear();throw new java.io.IOException("voice_authorization_required");}
                if(!Arrays.asList("next","previous","select_first","draft_fixture").contains(mode)){PROBE.reset();PUBLISHED.clear();}
                JSONObject before=PROBE.context();JSONObject oldPage=before.optJSONObject("pagination");
                if("select_first".equals(mode)) {
                    JSONObject first=before.getJSONArray("candidates").optJSONObject(0);
                    if(first==null||!"filehelper".equals(first.optString("chatId")))throw new java.io.IOException("diagnostic_fixture_missing");
                }
                if("draft_fixture".equals(mode)) {
                    JSONObject selected=before.optJSONObject("selected");
                    if(selected==null||!"filehelper".equals(selected.optString("chatId")))throw new java.io.IOException("diagnostic_fixture_missing");
                }
                int priorShown=oldPage==null?0:oldPage.optInt("shown_count");
                if("select_first".equals(mode)||"draft_fixture".equals(mode))priorShown=before.getJSONArray("candidates").length();
                boolean find="contacts".equals(mode)||"contact_filehelper".equals(mode);
                String action="select_first".equals(mode)?"wechat_select":"draft_fixture".equals(mode)?"wechat_dictate":find?"wechat_find":"previous".equals(mode)?"wechat_previous_page":"next".equals(mode)?"wechat_next_page":"pending".equals(mode)?"wechat_pending":"wechat_recent";
                String raw="select_first".equals(mode)?"第一个":"draft_fixture".equals(mode)?DRAFT_FIXTURE:"contact_filehelper".equals(mode)?"文件传输助手":"contacts".equals(mode)?query:"previous".equals(mode)?"上一页":"next".equals(mode)?"下一页":"pending".equals(mode)?"我有哪些微信等着回复":"查看最近微信";
                JSONObject typed=new JSONObject().put("action",action);
                if(find||"draft_fixture".equals(mode))typed.put(find?"query_span":"body_span",new JSONObject().put("start_cp",0).put("end_cp",raw.codePointCount(0,raw.length())));
                if("select_first".equals(mode))typed.put("number",1);
                String id="vx-"+WechatWire.hash("local-read-probe:"+UUID.randomUUID());
                JSONObject result=inbox.withVoiceTools(api->PROBE.execute(raw,
                        VoiceIntent.parse(raw,typed.toString()),id,before.getLong("revision"),
                        new WechatWire.Read() {
                            public boolean supportsInboxPage(){return api.supportsInboxPage();}
                            public boolean supportsContactCandidates(){return api.supportsContactCandidates();}
                            public long remainingMillis(){return api.remainingMillis();}
                            public JSONObject tool(String name,JSONObject args)throws Exception{return tool(name,args,remainingMillis());}
                            public JSONObject tool(String name,JSONObject args,long limit)throws Exception{
                                if(!Arrays.asList("wechat_get_connection_status","wechat_list_chats","wechat_get_messages","wechat_get_voice_inbox_page","wechat_get_voice_contact_candidates","wechat_search_contacts").contains(name))throw new SecurityException();
                                return api.tool(name,args,limit);
                            }
                        },new ConversationVoice.Sender(){
                            public JSONObject original(WechatVoice.Command c,String key,String text){throw new SecurityException();}
                            public JSONObject direct(WechatConversationState.Submission s){throw new SecurityException();}
                        }),budget-500);
                state=result.getString("state");
                JSONObject resultContext=result.getJSONObject("context");JSONArray candidates=resultContext.getJSONArray("candidates"),numbers=new JSONArray();
                JSONObject page=resultContext.optJSONObject("pagination");int duplicates=0,newCount=0;boolean helper=false;
                for(int i=0;i<candidates.length();i++) {
                    JSONObject candidate=candidates.getJSONObject(i);int number=candidate.getInt("number");numbers.put(number);
                    helper|="filehelper".equals(candidate.optString("chatId"));
                    if(number>priorShown){newCount++;if(!PUBLISHED.add(candidate.getString("chatId")))duplicates++;}
                }
                JSONObject summary=new JSONObject().put("state",state).put("candidate_count",candidates.length())
                        .put("candidate_numbers",numbers).put("new_candidate_count",newCount).put("repeated_new_candidates",duplicates)
                        .put("pagination",page==null?JSONObject.NULL:page)
                        .put("partial",result.optBoolean("partial")).put("failure_code",result.optString("failure_code",""))
                        .put("readback_valid",true).put("sends",0).put("budget_ms",budget);
                if(find||"select_first".equals(mode)||"draft_fixture".equals(mode)) {
                    JSONObject selected=resultContext.optJSONObject("selected");String draft=resultContext.optString("draft","");
                    summary.put("filehelper_candidate_present",helper).put("has_selected",selected!=null)
                            .put("selected_filehelper",selected!=null&&"filehelper".equals(selected.optString("chatId")))
                            .put("draft_length",draft.length()).put("draft_fixture_matches",DRAFT_FIXTURE.equals(draft));
                }
                WechatReadDiagnostics.finish(state);summary.put("diagnostics",WechatReadDiagnostics.snapshot());
                pending.setResultData(encode(summary));pending.setResultCode(0);
            } catch(Exception error) {
                state=WechatReadDiagnostics.code(error);WechatReadDiagnostics.finish(state);
                try{pending.setResultData(encode(new JSONObject().put("state","read_unavailable").put("failure_code",state)
                        .put("sends",0).put("diagnostics",WechatReadDiagnostics.snapshot())));pending.setResultCode(0);}
                catch(Exception ignored){pending.setResultCode(1);pending.setResultData("diagnostic_failed");}
            } finally {RUNNING.set(false);pending.finish();}
        },"NX1-ReadDiagnostic").start();
    }
    private static String encode(JSONObject value){return Base64.encodeToString(value.toString().getBytes(StandardCharsets.UTF_8),Base64.NO_WRAP);}
}
