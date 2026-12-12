package io.seagull.nx1.display;

import java.io.*;
import java.net.SocketTimeoutException;
import java.util.*;
import org.json.*;

/** Fixed names and monotonic durations only. Never retain arguments, text, identities or tokens. */
final class WechatReadDiagnostics {
    private static final ThreadLocal<Trace> ACTIVE=new ThreadLocal<>();
    private static final ArrayDeque<JSONObject> RECENT=new ArrayDeque<>();
    private static final Set<String> STAGES=new HashSet<>(Arrays.asList("provider","lock_wait","grant","refresh","mcp_init",
            "mcp_reuse","wechat_get_connection_status","wechat_list_chats","wechat_get_messages","wechat_get_voice_inbox_page","wechat_get_voice_contact_candidates","wechat_search_contacts"));
    private static final class Trace {
        final long start=now(); final String operation,tag; final JSONArray stages=new JSONArray();
        Trace(String operation,String tag){this.operation=operation;this.tag=tag;}
    }
    static long now(){return System.nanoTime()/1_000_000L;}
    static void begin(String operation,String tag) {
        if(!Arrays.asList("conversation_execute","recent","pending","next","previous","contacts","contact_filehelper","select_first","draft_fixture").contains(operation))return;
        ACTIVE.set(new Trace(operation,tag!=null&&tag.matches("vx-[0-9a-f]{64}")?tag.substring(3,19):""));
    }
    static String code(Throwable error) {
        if(error instanceof SocketTimeoutException || error instanceof java.util.concurrent.TimeoutException)return "deadline";
        if(error instanceof InterruptedIOException || error instanceof InterruptedException)return "cancelled";
        if(error instanceof WechatWire.Problem) {
            WechatWire.Problem p=(WechatWire.Problem)error;
            return p.invalidGrant?"authorization_required":p.status==403?"permission_denied":p.status==401?"identity_rejected":"http_error";
        }
        String message=error==null?null:error.getMessage();
        if("voice_inbox_timeout".equals(message)||"voice_contacts_timeout".equals(message))return "deadline";
        if("voice_authorization_required".equals(message)||"voice_scope_required".equals(message)||"voice_inbox_access_revoked".equals(message)||"voice_contacts_access_revoked".equals(message))return "authorization_required";
        if("account changed".equals(message)||"account_changed".equals(message))return "account_changed";
        if("account unavailable".equals(message)||"account_unavailable".equals(message)||"voice_inbox_account_unverified".equals(message)||"voice_contacts_account_unverified".equals(message))return "account_unavailable";
        if("voice_deadline_expired".equals(message))return "deadline";
        if(error instanceof JSONException || "rpc".equals(message)||"protocol".equals(message)||"aggregate_invalid".equals(message)||"voice_inbox_invalid_cursor".equals(message)||"voice_contacts_invalid_query".equals(message)
                ||"response type".equals(message)||"response limit".equals(message))return "invalid_response";
        if("tool_failed".equals(message))return "tool_error";
        if(error instanceof SecurityException)return "permission_denied";
        if(error instanceof IOException)return "transport_io";
        return "local_error";
    }
    static void stage(String name,long start,Throwable error) {
        Trace trace=ACTIVE.get();if(trace==null||!STAGES.contains(name)||trace.stages.length()>=20)return;
        try{trace.stages.put(new JSONObject().put("stage",name).put("at_ms",Math.max(0,start-trace.start))
                .put("duration_ms",Math.max(0,now()-start)).put("code",error==null?"ok":code(error)));}catch(JSONException ignored){}
    }
    static void finish(String result) {
        Trace trace=ACTIVE.get();ACTIVE.remove();if(trace==null)return;
        if(result==null||!result.matches("[a-z_]{1,40}"))result="unknown";
        try {
            JSONObject value=new JSONObject().put("operation",trace.operation).put("request_tag",trace.tag)
                    .put("elapsed_ms",Math.max(0,now()-trace.start)).put("result",result).put("stages",trace.stages);
            synchronized(RECENT){while(RECENT.size()>=4)RECENT.removeFirst();RECENT.addLast(value);}
        } catch(JSONException ignored){}
    }
    static JSONObject snapshot()throws JSONException {
        synchronized(RECENT){return new JSONObject().put("clock","monotonic_ms")
                .put("records",new JSONArray(new ArrayList<>(RECENT))).put("contains_content",false);}
    }
}
