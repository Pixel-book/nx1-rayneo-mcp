package io.seagull.nx1.display;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.database.Cursor;
import android.net.Uri;
import android.os.Binder;
import android.os.Bundle;
import android.os.SystemClock;
import java.io.IOException;
import java.util.Arrays;
import java.util.HashSet;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONObject;
import io.seagull.nx1.rayneobridge.TypedIntent;
import io.seagull.nx1.rayneobridge.VoiceIntent;

/** Fixed owner-voice operation; the official app never receives OAuth credentials. */
public final class WechatVoiceProvider extends ContentProvider {
    private WechatVoiceStore store;
    private final ConversationVoice conversation=new ConversationVoice(
            new WechatConversationState(SystemClock::elapsedRealtime,WechatConversationState.DEFAULT_TTL_MS));
    @Override public boolean onCreate(){store=new WechatVoiceStore(getContext());return true;}

    @Override public Bundle call(String method,String id,Bundle extras) {
        if(Binder.getCallingUid()!=OfficialVoiceAccess.verifiedUid(getContext())
                ||!OfficialVoiceAccess.HOST.equals(getCallingPackage()))throw new SecurityException("verified_host_required");
        long identity=Binder.clearCallingIdentity();
        try {
            if("capabilities".equals(method)) {
                if(id!=null||extras!=null&&!extras.isEmpty())throw new IllegalArgumentException("unexpected_arguments");
                return bundle(new JSONObject().put("authorization_present",WechatInbox.voice(getContext()).isAuthorized())
                        .put("protocol",1).put("max_timeout_ms",30000));
            }
            if("connection_status".equals(method)) {
                if(id!=null||extras==null||!extras.keySet().equals(new HashSet<>(Arrays.asList("deadline_elapsed")))
                        ||!(extras.get("deadline_elapsed") instanceof Long))throw new IllegalArgumentException("invalid_arguments");
                long remaining=extras.getLong("deadline_elapsed")-SystemClock.elapsedRealtime();
                if(remaining<1000||remaining>30000)throw new IllegalArgumentException("invalid_arguments");
                return bundle(connectionStatus(remaining));
            }
            if("conversation_context".equals(method)) {
                if(id!=null||extras==null||!extras.keySet().equals(new HashSet<>(Arrays.asList("deadline_elapsed")))
                        ||!(extras.get("deadline_elapsed") instanceof Long))throw new IllegalArgumentException("invalid_arguments");
                long remaining=extras.getLong("deadline_elapsed")-SystemClock.elapsedRealtime();
                if(remaining<1000||remaining>30000)throw new IllegalArgumentException("invalid_arguments");
                if(!WechatInbox.voice(getContext()).isAuthorized())conversation.reset();
                return bundle(new JSONObject().put("context",conversation.context()));
            }
            if("conversation_execute".equals(method)) {
                if(!WechatVoiceStore.validId(id)||extras==null
                        ||!extras.keySet().equals(new HashSet<>(Arrays.asList("utterance","intent_json","deadline_elapsed","expected_revision")))
                        ||!(extras.get("utterance") instanceof String)||!(extras.get("intent_json") instanceof String)
                        ||!(extras.get("deadline_elapsed") instanceof Long)||!(extras.get("expected_revision") instanceof Long))
                    throw new IllegalArgumentException("invalid_arguments");
                long deadline=extras.getLong("deadline_elapsed"),remaining=deadline-SystemClock.elapsedRealtime();
                long revision=extras.getLong("expected_revision");
                if(remaining<1000||remaining>30000||revision<0)throw new IllegalArgumentException("invalid_arguments");
                String raw=extras.getString("utterance");TypedIntent parsed;
                try{parsed=VoiceIntent.parse(raw,extras.getString("intent_json"));}
                catch(VoiceIntent.ParseException invalid){throw new IllegalArgumentException("invalid_typed_intent");}
                if(!VoiceIntent.isConversation(parsed)&&!VoiceIntent.WECHAT_SEND.equals(parsed.action))
                    throw new IllegalArgumentException("invalid_conversation_intent");
                if(WechatWritePolicy.isSendAction(parsed.action))
                    return bundle(conversationFailure("not_sent",WechatWritePolicy.NOTICE,id).put("sent",false));
                if(VoiceIntent.WECHAT_SEND.equals(parsed.action) && !WechatSendEvidence.full(raw,parsed)
                        || "wechat_send_draft".equals(parsed.action) && !WechatSendEvidence.draft(raw))
                    return bundle(conversationFailure("not_sent","这句的发送要求没能确认，消息未发出。",id).put("sent",false));
                return bundle(conversationExecute(id,raw,parsed,deadline,revision));
            }
            if("status".equals(method)) {
                if(extras!=null&&!extras.isEmpty()||!WechatVoiceStore.validId(id))throw new IllegalArgumentException("invalid_arguments");
                return bundle(store.status(id));
            }
            boolean typed="execute_typed".equals(method);
            if(!"execute".equals(method)&&!typed)throw new IllegalArgumentException("unknown_operation");
            if(!WechatVoiceStore.validId(id)||extras==null
                    ||!extras.keySet().equals(new HashSet<>(typed?Arrays.asList("utterance","intent_json","deadline_elapsed"):Arrays.asList("utterance","deadline_elapsed")))
                    ||typed&&!(extras.get("intent_json") instanceof String)
                    ||!(extras.get("utterance") instanceof String)||!(extras.get("deadline_elapsed") instanceof Long)) {
                throw new IllegalArgumentException("invalid_arguments");
            }
            String utterance=extras.getString("utterance");
            long deadline=extras.getLong("deadline_elapsed"),remaining=deadline-SystemClock.elapsedRealtime();
            if(utterance==null||utterance.isEmpty()||utterance.length()>4096||remaining<1000||remaining>30000) {
                throw new IllegalArgumentException("invalid_arguments");
            }
            if(!WechatWritePolicy.SEND_ENABLED)return bundle(WechatWritePolicy.denied(id));
            WechatVoice.Command command=null;
            if(typed) {
                TypedIntent intent;
                try{intent=VoiceIntent.parse(utterance,extras.getString("intent_json"));}
                catch(VoiceIntent.ParseException invalid){throw new IllegalArgumentException("invalid_typed_intent");}
                if(!VoiceIntent.WECHAT_SEND.equals(intent.action))throw new IllegalArgumentException("typed_action_not_send");
                if(!WechatSendEvidence.full(utterance,intent))return bundle(WechatVoiceStore.outcome("not_sent",false,id,"","",false)
                        .put("display_text","这句的发送要求没能确认，消息未发出。"));
                command=new WechatVoice.Command(intent.recipient.text,intent.body.text);
            } else {
                command=WechatVoice.parse(utterance);
                if(command==null)return bundle(WechatVoiceStore.outcome("unhandled_command",false,id,"","",false));
                if(!WechatSendEvidence.legacy(utterance,command))return bundle(WechatVoiceStore.outcome("not_sent",false,id,"","",false)
                        .put("display_text","这句的发送要求没能确认，消息未发出。"));
            }
            // Preserve the original ASR fingerprint; never manufacture a legacy command to satisfy its grammar.
            WechatVoiceStore.Reservation reservation=store.reserve(id,utterance,System.currentTimeMillis());
            if(!reservation.created)return bundle(reservation.result);
            return bundle(execute(id,utterance,deadline,command));
        } catch(IllegalArgumentException invalid) {
            Bundle result=new Bundle();result.putString("error",invalid.getMessage());return result;
        } catch(Exception unavailable) {
            try {
                if(WechatVoiceStore.validId(id)&&("execute".equals(method)||"execute_typed".equals(method)||"status".equals(method))) {
                    return bundle(WechatVoiceStore.outcome("storage_unavailable",null,
                            id,"","",false).put("storage_persisted",false));
                }
            } catch(Exception ignored) { }
            Bundle result=new Bundle();result.putString("error","voice_storage_unavailable");return result;
        } finally {Binder.restoreCallingIdentity(identity);}
    }

    private JSONObject connectionStatus(long remaining)throws Exception {
        try {
            WechatInbox inbox=WechatInbox.voice(getContext());
            if(!inbox.isAuthorized())return connection("authorization_required",null,null);
            JSONObject answer=inbox.withVoiceTools(api -> api.tool("wechat_get_connection_status",new JSONObject()),remaining);
            if(answer==null)return connection("unknown",null,null);
            Object auth=answer.opt("authenticated"),identity=answer.opt("identityVerified");
            Boolean authenticated=auth instanceof Boolean?(Boolean)auth:null;
            Boolean verified=identity instanceof Boolean?(Boolean)identity:null;
            boolean online="online".equals(answer.opt("state"))&&Boolean.TRUE.equals(authenticated)&&Boolean.TRUE.equals(verified);
            return connection(online?"online":"unknown",authenticated,verified);
        }catch(Exception unavailable){return connection("unknown",null,null);}
    }

    private JSONObject conversationExecute(String id,String raw,TypedIntent intent,long deadline,long revision)throws Exception {
        WechatReadDiagnostics.begin("conversation_execute",id);
        String diagnosticResult="unknown";
        long started=WechatReadDiagnostics.now();
        try {
            JSONObject result=conversationExecuteWithin(id,raw,intent,deadline-500,revision);
            diagnosticResult=result.optString("failure_code",result.optString("state","unknown"));
            if(diagnosticResult.isEmpty())diagnosticResult=result.optString("state","unknown");
            WechatReadDiagnostics.stage("provider",started,null);return result;
        } catch(Exception error) {
            diagnosticResult=WechatReadDiagnostics.code(error);WechatReadDiagnostics.stage("provider",started,error);throw error;
        } finally {WechatReadDiagnostics.finish(diagnosticResult);}
    }
    private JSONObject conversationExecuteWithin(String id,String raw,TypedIntent intent,long deadline,long revision)throws Exception {
        if(conversation.context().getLong("revision")!=revision)
            return conversationFailure("context_stale","会话已经变化，请查看当前草稿后再操作。",id);
        WechatInbox inbox=WechatInbox.voice(getContext());
        if(!inbox.isAuthorized()) {
            conversation.reset();
            return conversationFailure("send_authorization_required","微信语音连接尚未授权。",id);
        }
        AtomicReference<JSONObject> observed=new AtomicReference<>();
        try {
            long remaining=deadline-SystemClock.elapsedRealtime();
            if(remaining<1000)throw new IOException("voice_deadline_expired");
            return inbox.withVoiceTools(api -> {
                WechatWire.Read bounded=new WechatWire.Read() {
                    public boolean supportsInboxPage(){return api.supportsInboxPage();}
                    public boolean supportsContactCandidates(){return api.supportsContactCandidates();}
                    public long remainingMillis() {
                        return Math.max(0,Math.min(api.remainingMillis(),deadline-SystemClock.elapsedRealtime()));
                    }
                    public JSONObject tool(String name,JSONObject args)throws Exception {
                        if(remainingMillis()<=0)throw new IOException("voice_deadline_expired");
                        return api.tool(name,args);
                    }
                    public JSONObject tool(String name,JSONObject args,long maxMillis)throws Exception {
                        long remaining=remainingMillis();
                        if(remaining<=0||maxMillis<=0)throw new IOException("voice_deadline_expired");
                        return api.tool(name,args,Math.min(remaining,maxMillis));
                    }
                };
                JSONObject result=conversation.execute(raw,intent,id,revision,bounded,new ConversationVoice.Sender() {
                    public JSONObject direct(WechatConversationState.Submission submission)throws Exception {
                        String fingerprint="draft:"+WechatWire.hash(submission.account+"\n"+submission.chatId+"\n"+submission.text);
                        return persistedSend(bounded,submission.requestId,fingerprint,deadline,null,submission);
                    }
                    public JSONObject original(WechatVoice.Command command,String request,String utterance)throws Exception {
                        return persistedSend(bounded,request,utterance,deadline,command,null);
                    }
                });
                observed.set(result);return result;
            },remaining);
        }catch(Exception unavailable) {
            // A grant postcondition failure cannot erase an already observed send receipt or cause retry.
            if(observed.get()!=null) {
                long currentRevision;
                synchronized(conversation) {
                    JSONObject current=conversation.context(),loaded=observed.get().optJSONObject("context");
                    if(loaded!=null && loaded.optLong("revision",-1)==current.getLong("revision"))conversation.reset();
                    currentRevision=conversation.context().getLong("revision");
                }
                // A send request can resolve to a candidate search. Only a send outcome may survive,
                // without the loaded contact list, display names, private messages or draft.
                JSONObject reply=new JSONObject().put("state","read_unavailable").put("display_text","微信读取未完成，请重新查询。")
                        .put("idempotencyKey",id).put("sent",JSONObject.NULL).put("chatId","").put("approvalId","")
                        .put("context",new JSONObject().put("revision",currentRevision).put("stage","EMPTY"));
                JSONObject receipt=observed.get();String status=receipt.optString("state");
                if((VoiceIntent.WECHAT_SEND.equals(intent.action)||"wechat_send_draft".equals(intent.action))
                        && ("sent".equals(status)&&Boolean.TRUE.equals(receipt.opt("sent"))
                        || "not_sent".equals(status)&&Boolean.FALSE.equals(receipt.opt("sent"))
                        || "unconfirmed".equals(status)&&receipt.isNull("sent"))) {
                    for(String key:new String[]{"state","sent","chatId","approvalId","submissionKey","cached","storage_persisted"})
                        if(receipt.has(key))reply.put(key,receipt.get(key));
                    reply.put("display_text","sent".equals(status)?"微信已确认发出。":"not_sent".equals(status)
                            ?"本条微信未发送。":"微信是否发出还未确认，没有重复发送。");
                }
                return reply;
            }
            String code=WechatReadDiagnostics.code(unavailable);
            String text="deadline".equals(code)?"微信查询超时，还没确认会话；可以稍后再查。":
                    "authorization_required".equals(code)?"手机微信读取授权已失效，请在扩展重新连接。":
                    "permission_denied".equals(code)?"这项微信读取没有获得授权，请在手机核对权限。":
                    "account_unavailable".equals(code)?"微信账号暂时离线或身份尚未核对。":
                    "account_changed".equals(code)?"微信账号发生变化，这次结果没有显示。":
                    "invalid_response".equals(code)?"微信服务返回的会话数据无法核对，请稍后再查。":
                    "微信读取连接暂时失败，现有草稿保留。";
            return conversationFailure("read_unavailable",text,id).put("failure_code",code);
        }
    }

    private JSONObject conversationFailure(String state,String text,String id)throws Exception {
        return new JSONObject().put("state",state).put("display_text",text).put("idempotencyKey",id)
                .put("sent",JSONObject.NULL).put("chatId","").put("approvalId","").put("context",conversation.context());
    }

    /** One durable reservation for the actual submission, separate from the model/display call ID. */
    private JSONObject persistedSend(WechatWire.Read api,String id,String fingerprint,long deadline,
            WechatVoice.Command command,WechatConversationState.Submission submission)throws Exception {
        if(!WechatWritePolicy.SEND_ENABLED)return WechatWritePolicy.denied(id);
        WechatVoiceStore.Reservation reservation=store.reserve(id,fingerprint,System.currentTimeMillis());
        if(!reservation.created)return reservation.result;
        AtomicBoolean attempted=new AtomicBoolean();JSONObject result;
        String chat=submission==null?"":submission.chatId;
        try {
            WechatWire.Read guarded=(name,args) -> {
                if(SystemClock.elapsedRealtime()>=deadline)throw new IOException("voice_deadline_expired");
                if("wechat_send_message".equals(name)) {
                    store.markSubmitted(id,args,System.currentTimeMillis());
                    attempted.set(true);
                }
                return api.tool(name,args);
            };
            result=submission==null?WechatVoice.execute(guarded,command,id,true)
                    :WechatVoice.executeDirect(guarded,submission.chatId,submission.recipient,submission.text,id,true);
        } catch(Exception unavailable) {
            result=WechatVoiceStore.outcome(attempted.get()?"unconfirmed":"preflight_failed",attempted.get()?null:false,id,chat,"",false);
        }
        if(result==null)result=WechatVoiceStore.outcome(attempted.get()?"unconfirmed":"preflight_failed",attempted.get()?null:false,id,chat,"",false);
        if(!attempted.get()&&result.isNull("sent"))result=WechatVoiceStore.outcome("preflight_failed",false,id,chat,"",false);
        try{return store.finish(id,result,System.currentTimeMillis()).put("storage_persisted",true);}
        catch(Exception unavailable) {
            return WechatVoiceStore.outcome(attempted.get()?"unconfirmed":"storage_unavailable",attempted.get()?null:false,
                    id,chat,"",false).put("storage_persisted",false);
        }
    }
    private static JSONObject connection(String state,Boolean authenticated,Boolean verified)throws Exception {
        return new JSONObject().put("state",state).put("authenticated",authenticated==null?JSONObject.NULL:authenticated)
                .put("identity_verified",verified==null?JSONObject.NULL:verified);
    }

    private JSONObject execute(String id,String utterance,long deadline,WechatVoice.Command command) throws Exception {
        if(!WechatWritePolicy.SEND_ENABLED)return WechatWritePolicy.denied(id);
        AtomicBoolean attempted=new AtomicBoolean();
        AtomicReference<JSONObject> observed=new AtomicReference<>();
        JSONObject result;
        try {
            WechatInbox inbox=WechatInbox.voice(getContext());
            if(!inbox.isAuthorized())result=WechatVoiceStore.outcome("send_authorization_required",false,id,"","",false);
            else {
                long remaining=deadline-SystemClock.elapsedRealtime();
                if(remaining<1000)throw new IOException("voice_deadline_expired");
                result=inbox.withVoiceTools(api -> {
                    WechatWire.Read guarded=(name,args) -> {
                        if(SystemClock.elapsedRealtime()>=deadline)throw new IOException("voice_deadline_expired");
                        if("wechat_send_message".equals(name)) {
                            store.markSubmitted(id,args,System.currentTimeMillis());
                            // The durable marker is in place before the first possible send invocation.
                            attempted.set(true);
                        }
                        return api.tool(name,args);
                    };
                    JSONObject done=command==null?WechatVoice.execute(guarded,utterance,id,true)
                            :WechatVoice.execute(guarded,command,id,true);
                    observed.set(done);return done;
                },remaining);
            }
        } catch(Exception failure) {
            result=observed.get();
            if(result==null)result=WechatVoiceStore.outcome(attempted.get()?"unconfirmed":"preflight_failed",
                    attempted.get()?null:false,id,"","",false);
        }
        if(result==null)result=WechatVoiceStore.outcome(attempted.get()?"unconfirmed":"preflight_failed",
                attempted.get()?null:false,id,"","",false);
        if(!attempted.get()&&result.isNull("sent")) {
            result=WechatVoiceStore.outcome("preflight_failed",false,id,"","",false);
        }
        try {return store.finish(id,result,System.currentTimeMillis()).put("storage_persisted",true);}
        catch(Exception unavailable) {
            // The earlier reservation remains the no-retry barrier even if its final update fails.
            return WechatVoiceStore.outcome(attempted.get()?"unconfirmed":"storage_unavailable",
                    attempted.get()?null:false,id,"","",false).put("storage_persisted",false);
        }
    }
    private static Bundle bundle(JSONObject json){Bundle result=new Bundle();result.putString("result",json.toString());return result;}
    @Override public Cursor query(Uri u,String[] p,String s,String[] a,String o){throw new UnsupportedOperationException();}
    @Override public String getType(Uri u){return null;}
    @Override public Uri insert(Uri u,ContentValues v){throw new UnsupportedOperationException();}
    @Override public int delete(Uri u,String s,String[] a){throw new UnsupportedOperationException();}
    @Override public int update(Uri u,ContentValues v,String s,String[] a){throw new UnsupportedOperationException();}
}
