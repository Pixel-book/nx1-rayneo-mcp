package io.seagull.nx1.rayneobridge;

import android.content.ContentProviderClient;
import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.ProviderInfo;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Bundle;
import android.os.Looper;
import android.os.SystemClock;
import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Future;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.SynchronousQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.JSONObject;

/** Fixed IPC only. Runs in the verified official process; credentials remain in the extension. */
public final class WechatVoiceClient {
    static final String PACKAGE = "io.seagull.nx1.display";
    static final String AUTHORITY = PACKAGE + ".voice";
    // Pin the locally signed companion certificate, independently from the module certificate.
    static final String SIGNER = io.seagull.nx1.config.PublicConfig.COMPANION_SIGNER_SHA256;
    private static final String PROVIDER = PACKAGE + ".WechatVoiceProvider";
    private static final Pattern COMMAND=Pattern.compile(
            "^[ \\t]*(?:(?i:hey[ \\t]+rayneo)[ \\t]*[，,、：:]?[ \\t]*)?给([^\\r\\n]{1,40}?)发微信说([\\s\\S]+)$");
    private static final Set<String> FALSE_STATES = new HashSet<>(Arrays.asList(
            "send_authorization_required", "store_full", "recipient_ambiguous", "recipient_not_found",
            "direct_send_unavailable", "contacts_incomplete", "unhandled_command", "invalid_request_id",
            "cancelled_before_send", "preflight_failed", "not_sent"));
    private static final Set<String> UNKNOWN_STATES = new HashSet<>(Arrays.asList(
            "unconfirmed", "request_conflict", "not_found", "storage_unavailable"));
    private static final Set<String> CONVERSATION_STATES = new HashSet<>(Arrays.asList(
            "recent_chats", "waiting_replies", "contact_candidates", "recipient_pending", "selected", "reply_options",
            "dictating", "draft", "cancelled", "repeat", "context_stale", "session_expired", "selection_required",
            "choice_invalid", "account_changed", "read_unavailable", "model_context_stale"));
    private static final Set<String> READ_FAILURES = new HashSet<>(Arrays.asList(
            "", "deadline", "budget_exhausted", "authorization_required", "permission_denied", "identity_rejected",
            "account_unavailable", "account_changed", "invalid_response", "transport_io", "tool_error", "http_error", "cancelled", "local_error", "scan_limit"));
    // No queued calls: a timed-out Binder may still be running and retains its worker until return.
    private static final ThreadPoolExecutor CALLS = new ThreadPoolExecutor(0, 2, 15L, TimeUnit.SECONDS,
            new SynchronousQueue<Runnable>(), runnable -> {
                Thread thread = new Thread(runnable, "NX1-WechatIPC");
                thread.setDaemon(true); return thread;
            }, new ThreadPoolExecutor.AbortPolicy());
    interface Clock { long now(); }
    interface Transport {
        JSONObject call(String method, String id, String utterance, long providerDeadline) throws Exception;
    }
    private static final Clock CLOCK = SystemClock::elapsedRealtime;
    private static final class Unavailable extends Exception {
        final String state;
        Unavailable(String state) { super(state); this.state=state; }
    }
    private WechatVoiceClient() {}

    /** Length-prefixed original values: no trimming, normalization, random salt or implicit round counter. */
    public static String requestId(String rawSid, String dialog, String round, String finalAsr) {
        field(rawSid, 1024, true); field(dialog, 1024, false);
        field(round, 256, false); field(finalAsr, 4096, true);
        try {
            ByteArrayOutputStream bytes = new ByteArrayOutputStream();
            DataOutputStream out = new DataOutputStream(bytes);
            out.write("nx1-wechat-voice-v1\u0000".getBytes(StandardCharsets.UTF_8));
            for (String value : new String[]{rawSid, dialog, round, finalAsr}) {
                byte[] encoded = value.getBytes(StandardCharsets.UTF_8);
                out.writeInt(encoded.length); out.write(encoded);
            }
            out.flush(); return "vx-" + hex(MessageDigest.getInstance("SHA-256").digest(bytes.toByteArray()));
        } catch (Exception impossible) { throw new IllegalStateException("request_digest_unavailable"); }
    }
    public static String requestId(String rawSid,String dialog,int round,String finalAsr) {
        return requestId(rawSid,dialog,Integer.toString(round),finalAsr);
    }
    public static boolean matchesCommand(String utterance) {
        try { field(utterance,4096,true); } catch (IllegalArgumentException invalid) { return false; }
        Matcher match=COMMAND.matcher(utterance);
        return match.matches()&&!match.group(1).trim().isEmpty()&&!match.group(2).trim().isEmpty()
                &&match.group(1).indexOf('\u0000')<0&&match.group(2).indexOf('\u0000')<0;
    }

    public static JSONObject execute(Context context, String rawSid, String dialog, String round,
                                     String finalAsr, long deadlineElapsed) {
        background();
        return executeWith(new AndroidTransport(context), rawSid, dialog, round, finalAsr, deadlineElapsed, CLOCK);
    }
    public static JSONObject execute(Context context,String rawSid,String dialog,int round,String finalAsr,long deadlineElapsed) {
        return execute(context,rawSid,dialog,Integer.toString(round),finalAsr,deadlineElapsed);
    }
    public static JSONObject status(Context context, String id, long deadlineElapsed) {
        background(); return statusWith(new AndroidTransport(context), id, deadlineElapsed, CLOCK);
    }
    public static JSONObject capabilities(Context context, long deadlineElapsed) {
        background(); return capabilitiesWith(new AndroidTransport(context), deadlineElapsed, CLOCK);
    }
    public static JSONObject executeTyped(Context context, String sid, String dialog, int round,
                                          String asr, TypedIntent intent, long deadline) throws VoiceIntent.ParseException {
        background();
        String encoded=VoiceIntent.encode(intent);
        TypedIntent checked=VoiceIntent.parse(asr,encoded);
        if (!VoiceIntent.WECHAT_SEND.equals(checked.action) || !checked.asrSha256.equals(intent.asrSha256))
            throw new IllegalArgumentException("source_mismatch");
        return executeWithMethod(new AndroidTransport(context,encoded),sid,dialog,Integer.toString(round),
                asr,deadline,CLOCK,"execute_typed");
    }
    /** Reads the extension's local snapshot only; no network or OAuth operation is performed here. */
    public static JSONObject conversationContext(Context context,long deadline) {
        background();return conversationContextWith(new AndroidTransport(context),deadline,CLOCK);
    }
    public static JSONObject executeConversation(Context context,String sid,String dialog,int round,String raw,
                                                  TypedIntent intent,long expectedRevision,long deadline) throws VoiceIntent.ParseException {
        background();
        if(expectedRevision<0)throw new IllegalArgumentException("invalid_revision");
        String encoded=VoiceIntent.encode(intent);
        TypedIntent checked=VoiceIntent.parse(raw,encoded);
        if((!VoiceIntent.isConversation(checked) && !VoiceIntent.WECHAT_SEND.equals(checked.action))
                || !checked.asrSha256.equals(intent.asrSha256))throw new IllegalArgumentException("source_mismatch");
        boolean sending=VoiceIntent.WECHAT_SEND.equals(checked.action)||"wechat_send_draft".equals(checked.action);
        return executeConversationWith(new AndroidTransport(context,encoded,expectedRevision),sid,dialog,
                Integer.toString(round),raw,sending,deadline,CLOCK);
    }
    public static JSONObject connection(Context context,long deadline) {
        background(); remaining(deadline,CLOCK,1000);
        try {
            JSONObject reply=invoke(new AndroidTransport(context),"connection_status",null,null,deadline,deadline,CLOCK);
            if (reply!=null && reply.length()==3 && reply.opt("state") instanceof String
                    && (reply.opt("authenticated") instanceof Boolean || reply.opt("authenticated")==JSONObject.NULL)
                    && (reply.opt("identity_verified") instanceof Boolean || reply.opt("identity_verified")==JSONObject.NULL)
                    && Arrays.asList("online","offline","unknown","authorization_required").contains(reply.opt("state"))) return reply;
        } catch (InterruptedException stopped) { Thread.currentThread().interrupt(); }
        catch (Exception unavailable) { }
        JSONObject result=new JSONObject();put(result,"state","unknown");
        put(result,"authenticated",null);put(result,"identity_verified",null);return result;
    }
    public static JSONObject unconfirmed(String requestId) {
        requireId(requestId);return result("unconfirmed",null,requestId,"","",false);
    }
    private static void background() {
        if (Looper.myLooper() == Looper.getMainLooper()) throw new IllegalStateException("background_thread_required");
    }

    static JSONObject executeWith(Transport transport, String sid, String dialog, String round,
                                  String asr, long deadline, Clock clock) {
        if (!matchesCommand(asr)) return result("unhandled_command",false,requestId(sid,dialog,round,asr),"","",false);
        return executeWithMethod(transport,sid,dialog,round,asr,deadline,clock,"execute");
    }
    static JSONObject conversationContextWith(Transport transport,long deadline,Clock clock) {
        remaining(deadline,clock,1000);
        try {
            JSONObject response=invoke(transport,"conversation_context",null,null,deadline,deadline,clock);
            if(response!=null && response.length()==1 && validContext(response.optJSONObject("context"))) {
                JSONObject out=new JSONObject();put(out,"context",response.getJSONObject("context"));return out;
            }
            return conversationFailure("conversation_invalid_reply","",false);
        } catch(Unavailable absent){return conversationFailure(conversationState(absent.state),"",false);}
        catch(TimeoutException expired){return conversationFailure("conversation_timeout","",false);}
        catch(SecurityException denied){return conversationFailure("conversation_permission_denied","",false);}
        catch(InterruptedException stopped){Thread.currentThread().interrupt();}
        catch(Exception unavailable){ }
        return conversationFailure("conversation_context_unavailable","",false);
    }
    static JSONObject executeConversationWith(Transport transport,String sid,String dialog,String round,String raw,
                                               boolean sending,long deadline,Clock clock) {
        String id=requestId(sid,dialog,round,raw);remaining(deadline,clock,1000);
        try {
            JSONObject response=invoke(transport,"conversation_execute",id,raw,deadline,deadline,clock);
            JSONObject checked=conversationReceipt(response,id,sending);
            if(checked!=null)return checked;
            return conversationFailure(sending?"unconfirmed":"conversation_invalid_reply",id,sending);
        } catch(Unavailable absent){return conversationFailure(conversationState(absent.state),id,sending);}
        catch(TimeoutException expired){return conversationFailure(sending?"unconfirmed":"conversation_timeout",id,sending);}
        catch(SecurityException denied){return conversationFailure(sending?"unconfirmed":"conversation_permission_denied",id,sending);}
        catch(InterruptedException stopped){Thread.currentThread().interrupt();}
        catch(Exception uncertain){ /* A send may have crossed Binder. Never retry execute or invent a receipt. */ }
        return conversationFailure(sending?"unconfirmed":"read_unavailable",id,sending);
    }
    private static boolean validContext(JSONObject context) {
        if(context==null)return false;
        Object revision=context.opt("revision");
        if(!(revision instanceof Integer) && !(revision instanceof Long) || ((Number)revision).longValue()<0
                || !string(context,"stage").matches("[A-Za-z_]{1,40}"))return false;
        try{field(context.toString(),16000,true);return true;}catch(IllegalArgumentException invalid){return false;}
    }
    private static JSONObject conversationReceipt(JSONObject response,String id,boolean sending) {
        if(response==null || !id.equals(string(response,"idempotencyKey")) || !response.has("sent")
                || !(response.opt("chatId") instanceof String) || !(response.opt("approvalId") instanceof String)
                || !validContext(response.optJSONObject("context")))return null;
        Object sent=response.opt("sent");String state=string(response,"state"),chat=string(response,"chatId"),approval=string(response,"approvalId");
        if(!(sent instanceof Boolean) && sent!=JSONObject.NULL || !sending && sent!=JSONObject.NULL
                || !chat.isEmpty() && !validChat(chat) || !approval.isEmpty() && !approval.matches("[A-Za-z0-9_-]{24}"))return null;
        if(!CONVERSATION_STATES.contains(state) && !FALSE_STATES.contains(state) && !UNKNOWN_STATES.contains(state) && !"sent".equals(state))return null;
        if(Boolean.TRUE.equals(sent)) {
            if(!"sent".equals(state) || chat.isEmpty() || approval.isEmpty() || Boolean.FALSE.equals(response.opt("storage_persisted")))return null;
        } else if("sent".equals(state) || Boolean.FALSE.equals(sent) && !FALSE_STATES.contains(state))return null;
        for(String key:new String[]{"needs_model","cached","storage_persisted"})if(response.has(key) && !(response.opt(key) instanceof Boolean))return null;
        if(response.has("model_mode") && (!"revise".equals(response.opt("model_mode"))
                || !Boolean.TRUE.equals(response.opt("needs_model"))))return null;
        if(response.has("submissionKey") && !string(response,"submissionKey").matches("vx-[0-9a-f]{64}"))return null;
        try{field(string(response,"display_text"),160,true);}catch(IllegalArgumentException invalid){return null;}
        JSONObject out=new JSONObject();
        for(String key:new String[]{"idempotencyKey","state","display_text","sent","chatId","approvalId","context",
                "needs_model","model_mode","submissionKey","cached","storage_persisted"})if(response.has(key))put(out,key,response.opt(key));
        if(response.opt("partial") instanceof Boolean)put(out,"partial",response.opt("partial"));
        if(response.opt("failure_code") instanceof String && READ_FAILURES.contains(response.opt("failure_code")))
            put(out,"failure_code",response.opt("failure_code"));
        return out;
    }
    private static String conversationState(String state) {
        return "provider_missing".equals(state)?"conversation_extension_unavailable":state;
    }
    private static JSONObject conversationFailure(String state,String id,boolean sending) {
        JSONObject out=result(state,null,id,"","",false);
        put(out,"failure_code","conversation_timeout".equals(state)?"ipc_deadline":
                "conversation_invalid_reply".equals(state)?"ipc_invalid_response":
                "conversation_permission_denied".equals(state)?"ipc_permission_denied":
                "client_busy".equals(state)?"ipc_busy":
                "conversation_extension_unavailable".equals(state)?"extension_unavailable":
                "host_rejected".equals(state)||"provider_untrusted".equals(state)?"identity_rejected":"ipc_unavailable");
        if("conversation_extension_unavailable".equals(state))put(out,"display_text","手机扩展还不支持微信多轮操作，请更新或打开雷鸟扩展。");
        else if(!sending && "conversation_timeout".equals(state))put(out,"display_text","微信查询等待超时，这次没有确认会话；可以稍后再查。");
        else if(!sending && "conversation_invalid_reply".equals(state))put(out,"display_text","手机扩展返回的微信结果无法核对，这次没有显示。");
        else if(!sending && "conversation_permission_denied".equals(state))put(out,"display_text","雷鸟与手机扩展的本地访问尚未授权，请在手机核对。");
        else if(!sending && "client_busy".equals(state))put(out,"display_text","上一轮微信查询还在结束，请稍后再查。");
        else if(!sending && !"host_rejected".equals(state) && !"provider_untrusted".equals(state))
            put(out,"display_text","微信会话暂时无法读取，请稍后再查。");
        return out;
    }
    private static JSONObject executeWithMethod(Transport transport,String sid,String dialog,String round,
                                                 String asr,long deadline,Clock clock,String method) {
        String id=requestId(sid,dialog,round,asr);
        long remaining=remaining(deadline,clock,1000);
        // Allow one local status lookup after a lost response, without extending the caller's deadline.
        long waitUntil=remaining>=2500 ? deadline-Math.min(1000,remaining/4) : deadline;
        try {
            JSONObject response=invoke(transport,method,id,asr,deadline,waitUntil,clock);
            JSONObject checked=receipt(response,id);
            if (checked!=null) return checked;
        } catch (Unavailable absent) { return result(absent.state,null,id,"","",false); }
        catch (InterruptedException stopped) {
            Thread.currentThread().interrupt(); return result("unconfirmed",null,id,"","",false);
        } catch (Exception uncertain) { /* The remote send may already have happened. Never replay execute. */ }
        if (!Thread.currentThread().isInterrupted() && deadline-clock.now()>0) {
            try {
                JSONObject checked=receipt(invoke(transport,"status",id,null,deadline,deadline,clock),id);
                if (checked!=null) { put(checked,"recovered_via_status",true); return checked; }
            } catch (InterruptedException stopped) { Thread.currentThread().interrupt(); }
            catch (Exception unavailable) { /* Remain unknown; no further attempts. */ }
        }
        return result("unconfirmed",null,id,"","",false);
    }
    static JSONObject statusWith(Transport transport,String id,long deadline,Clock clock) {
        requireId(id); remaining(deadline,clock,1000);
        try {
            JSONObject checked=receipt(invoke(transport,"status",id,null,deadline,deadline,clock),id);
            return checked!=null?checked:result("invalid_receipt",null,id,"","",false);
        } catch (Unavailable absent) { return result(absent.state,null,id,"","",false); }
        catch (InterruptedException stopped) { Thread.currentThread().interrupt(); }
        catch (Exception unavailable) { }
        return result("unconfirmed",null,id,"","",false);
    }
    static JSONObject capabilitiesWith(Transport transport,long deadline,Clock clock) {
        remaining(deadline,clock,1000);
        String state="unavailable";
        try {
            JSONObject reply=invoke(transport,"capabilities",null,null,deadline,deadline,clock);
            if (reply!=null && reply.length()==3 && reply.opt("authorization_present") instanceof Boolean
                    && Integer.valueOf(1).equals(reply.opt("protocol"))
                    && Integer.valueOf(30000).equals(reply.opt("max_timeout_ms"))) {
                return capability((Boolean)reply.opt("authorization_present"),"available");
            }
            state="invalid_capabilities";
        } catch (Unavailable absent) { state=absent.state; }
        catch (InterruptedException stopped) { Thread.currentThread().interrupt(); }
        catch (Exception unavailable) { }
        return capability(null,state);
    }
    private static JSONObject invoke(Transport transport,String method,String id,String utterance,
                                     long providerDeadline,long waitUntil,Clock clock) throws Exception {
        if (waitUntil-clock.now()<=0) throw new TimeoutException();
        Future<JSONObject> future;
        try {
            future=CALLS.submit(() -> {
                // Recheck on the actual worker, so scheduler delay cannot start an expired execute.
                long left=providerDeadline-clock.now();
                if (left<(method.startsWith("execute")||"conversation_execute".equals(method)?1000:1) || clock.now()>=waitUntil) throw new TimeoutException();
                return transport.call(method,id,utterance,providerDeadline);
            });
        } catch (RejectedExecutionException busy) { throw new Unavailable("client_busy"); }
        try {
            long left=waitUntil-clock.now();
            if (left<=0) throw new TimeoutException();
            return future.get(left,TimeUnit.MILLISECONDS);
        } catch (ExecutionException failed) {
            Throwable cause=failed.getCause();
            if (cause instanceof Exception) throw (Exception)cause;
            throw new IllegalStateException("ipc_failed");
        }
        // Do not Future.cancel: interrupting a Future does not mean the Binder operation has stopped.
    }

    private static JSONObject receipt(JSONObject reply,String id) {
        if (reply==null || !id.equals(string(reply,"idempotencyKey")) || !reply.has("sent")
                || !(reply.opt("cached") instanceof Boolean) || !(reply.opt("chatId") instanceof String)
                || !(reply.opt("approvalId") instanceof String)) return null;
        Object sent=reply.opt("sent");
        if (!(sent instanceof Boolean) && sent!=JSONObject.NULL) return null;
        String state=string(reply,"state"),chat=string(reply,"chatId"),approval=string(reply,"approvalId");
        boolean cached=(Boolean)reply.opt("cached");
        if (!chat.isEmpty()&&!validChat(chat) || !approval.isEmpty()&&!approval.matches("[A-Za-z0-9_-]{24}")) return null;
        if (reply.has("storage_persisted")&&!(reply.opt("storage_persisted") instanceof Boolean)) return null;
        if (Boolean.TRUE.equals(sent)) {
            if (!"sent".equals(state) || Boolean.FALSE.equals(reply.opt("storage_persisted"))) return null;
            if (chat.isEmpty()||approval.isEmpty()) {
                // Old success tombstones remain a replay barrier, but no longer carry a bound receipt.
                return cached&&"tombstone".equals(string(reply,"store_phase"))
                        ?result("receipt_details_expired",null,id,"","",true):null;
            }
            return result("sent",true,id,chat,approval,cached);
        }
        if (Boolean.FALSE.equals(sent)) {
            if (!FALSE_STATES.contains(state)) return null;
            return result(state,false,id,chat,approval,cached);
        }
        return UNKNOWN_STATES.contains(state)?result(state,null,id,chat,approval,cached):null;
    }

    private static final class AndroidTransport implements Transport {
        private final Context context;
        private final String intentJson;
        private final long expectedRevision;
        AndroidTransport(Context context) { this(context,null); }
        AndroidTransport(Context context,String intentJson) {this(context,intentJson,-1);}
        AndroidTransport(Context context,String intentJson,long expectedRevision) {
            if (context==null) throw new IllegalArgumentException("context_required");
            this.context=context;this.intentJson=intentJson;this.expectedRevision=expectedRevision;
        }
        @Override public JSONObject call(String method,String id,String utterance,long deadline) throws Exception {
            verifyProvider();
            try (ContentProviderClient client=context.getContentResolver()
                    .acquireUnstableContentProviderClient(Uri.parse("content://"+AUTHORITY))) {
                if (client==null) throw new Unavailable("provider_missing");
                verifyProvider();
                Bundle extras=null;
                boolean conversation="conversation_context".equals(method)||"conversation_execute".equals(method);
                if ("execute".equals(method)||"execute_typed".equals(method)||"conversation_execute".equals(method)) {
                    if (deadline-SystemClock.elapsedRealtime()<1000) throw new TimeoutException();
                    extras=new Bundle();extras.putString("utterance",utterance);extras.putLong("deadline_elapsed",deadline);
                    if ("execute_typed".equals(method)||"conversation_execute".equals(method)) extras.putString("intent_json",intentJson);
                    if ("conversation_execute".equals(method)) extras.putLong("expected_revision",expectedRevision);
                } else if ("connection_status".equals(method)||"conversation_context".equals(method)) {
                    if (deadline-SystemClock.elapsedRealtime()<1000) throw new TimeoutException();
                    extras=new Bundle();extras.putLong("deadline_elapsed",deadline);
                } else if (SystemClock.elapsedRealtime()>=deadline) throw new TimeoutException();
                Bundle response=client.call(method,id,extras);
                if(conversation && response!=null && response.size()==1 && "unknown_operation".equals(response.get("error")))
                    throw new Unavailable("conversation_extension_unavailable");
                if (response==null||response.size()!=1||!(response.get("result") instanceof String)) return null;
                String json=response.getString("result");
                return json!=null&&json.length()<=(conversation?20000:8192)?new JSONObject(json):null;
            }
        }
        private void verifyProvider() throws Unavailable {
            if (!OfficialIdentity.HOST.equals(context.getPackageName())
                    || OfficialIdentity.verifiedUid(context)!=android.os.Process.myUid()) throw new Unavailable("host_rejected");
            PackageManager manager=context.getPackageManager();
            ProviderInfo provider=manager.resolveContentProvider(AUTHORITY,0);
            if (provider==null) throw new Unavailable("provider_missing");
            try {
                PackageInfo pkg=manager.getPackageInfo(PACKAGE,PackageManager.GET_SIGNING_CERTIFICATES);
                if (!PACKAGE.equals(provider.packageName)||!PROVIDER.equals(provider.name)
                        ||!AUTHORITY.equals(provider.authority)||!provider.exported||!provider.enabled
                        ||provider.applicationInfo==null||!provider.applicationInfo.enabled
                        ||!PACKAGE.equals(provider.processName)||!PACKAGE.equals(pkg.packageName)
                        ||pkg.getLongVersionCode()<8||pkg.sharedUserId!=null||pkg.applicationInfo==null
                        ||pkg.applicationInfo.uid!=provider.applicationInfo.uid||pkg.signingInfo==null) {
                    throw new Unavailable("provider_untrusted");
                }
                Signature[] signers=pkg.signingInfo.getApkContentsSigners();
                if (signers==null||signers.length!=1
                        ||!SIGNER.equals(hex(MessageDigest.getInstance("SHA-256").digest(signers[0].toByteArray())))) {
                    throw new Unavailable("provider_untrusted");
                }
            } catch (Unavailable invalid) { throw invalid; }
            catch (Exception unavailable) { throw new Unavailable("provider_untrusted"); }
        }
    }

    private static long remaining(long deadline,Clock clock,long minimum) {
        long now=clock.now();
        if (deadline<now || deadline-now<minimum || deadline-now>30000) throw new IllegalArgumentException("invalid_deadline");
        return deadline-now;
    }
    private static void field(String value,int maximum,boolean required) {
        if (value==null||value.length()>maximum||required&&value.trim().isEmpty()) throw new IllegalArgumentException("invalid_voice_context");
        for (int i=0;i<value.length();i++) {
            char c=value.charAt(i);
            if (Character.isHighSurrogate(c)) {
                if (++i>=value.length()||!Character.isLowSurrogate(value.charAt(i))) throw new IllegalArgumentException("invalid_unicode");
            } else if (Character.isLowSurrogate(c)) throw new IllegalArgumentException("invalid_unicode");
        }
    }
    private static void requireId(String id) {
        if (id==null||!id.matches("vx-[0-9a-f]{64}")) throw new IllegalArgumentException("invalid_request_id");
    }
    private static boolean validChat(String chat) {
        return chat.matches("[A-Za-z0-9_][A-Za-z0-9_@.-]{0,255}")&&!chat.endsWith("@chatroom");
    }
    private static String hex(byte[] bytes) {
        char[] digits="0123456789abcdef".toCharArray();StringBuilder out=new StringBuilder(bytes.length*2);
        for(byte b:bytes){out.append(digits[(b&255)>>>4]);out.append(digits[b&15]);}return out.toString();
    }
    private static String string(JSONObject object,String key) { Object value=object.opt(key);return value instanceof String?(String)value:""; }
    private static void put(JSONObject target,String key,Object value) {
        try { target.put(key,value==null?JSONObject.NULL:value); }
        catch (Exception impossible) { throw new IllegalStateException("result_encoding_failed"); }
    }
    private static JSONObject capability(Boolean present,String state) {
        JSONObject out=new JSONObject();put(out,"state",state);put(out,"authorization_present",present);
        put(out,"protocol",1);put(out,"max_timeout_ms",30000);return out;
    }
    private static JSONObject result(String state,Boolean sent,String id,String chat,String approval,boolean cached) {
        String text;
        if (Boolean.TRUE.equals(sent)) text=cached?"这条微信此前已确认发出。":"微信已确认发出。";
        else if ("provider_missing".equals(state)) text="还没连接到雷鸟扩展，请在手机打开扩展。";
        else if ("provider_untrusted".equals(state)||"host_rejected".equals(state)) text="扩展身份未通过核验。";
        else if ("send_authorization_required".equals(state)) text="微信发送还没授权，本条未发送。";
        else if ("recipient_ambiguous".equals(state)) text="有多个同名联系人，本条未发送。";
        else if ("recipient_not_found".equals(state)) text="没找到完全同名的联系人，本条未发送。";
        else if ("direct_send_unavailable".equals(state)) text="这个会话暂时不能直接发送，本条未发送。";
        else if ("receipt_details_expired".equals(state)) text="已有旧请求记录，回执详情已清理，没有重复发送。";
        else if (Boolean.FALSE.equals(sent)) text="本条微信未发送，请在手机查看状态。";
        else text="这条微信是否发出尚未确认，没有重复发送。";
        JSONObject out=new JSONObject();put(out,"state",state);put(out,"sent",sent);put(out,"idempotencyKey",id);
        put(out,"chatId",chat);put(out,"approvalId",approval);put(out,"cached",cached);put(out,"display_text",text);return out;
    }
}
