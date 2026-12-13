package io.seagull.nx1.display;

import android.os.*;
import io.seagull.nx1.rayneobridge.*;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.lang.reflect.*;
import java.util.*;
import org.json.*;

/** All data is synthetic; even direct HTTPS calls are captured in a local URL handler. */
public final class StudyReadOnlyTest {
    static int checks, apiCalls, postCalls, sockets, sequence;
    static final String ID="vx-0000000000000000000000000000000000000000000000000000000000000001";
    static void check(boolean yes,String reason){checks++;if(!yes)throw new AssertionError(reason);}
    static JSONObject obj(Object... values)throws Exception{return WechatWire.obj(values);}
    static JSONObject span(String raw,String text)throws Exception {
        int start=raw.indexOf(text),cp=raw.codePointCount(0,start);
        return obj("start_cp",cp,"end_cp",cp+text.codePointCount(0,text.length()));
    }
    static final WechatWire.Read FORBIDDEN=(name,args)->{apiCalls++;throw new AssertionError("unexpected API");};
    static void denied(JSONObject result)throws Exception {
        check("not_sent".equals(result.getString("state")),"definite not_sent");
        check(Boolean.FALSE.equals(result.opt("sent")),"explicit false receipt");
        check(WechatWritePolicy.NOTICE.equals(result.getString("display_text")),"readonly user copy");
        check(result.getString("chatId").isEmpty()&&result.getString("approvalId").isEmpty(),"no recipient/receipt fabricated");
    }
    static void direct()throws Exception {
        check(!WechatWritePolicy.SEND_ENABLED,"compile time no send");
        for(boolean grant:new boolean[]{false,true}) {
            denied(WechatVoice.execute(FORBIDDEN,"给本机样例发微信说本机测试",ID,grant));
            denied(WechatVoice.execute(FORBIDDEN,new WechatVoice.Command("本机样例","本机测试"),ID,grant));
            denied(WechatVoice.executeDirect(FORBIDDEN,"wxid_fixture","本机样例","本机测试",ID,grant));
        }
        WechatVoice.Clock clock=new WechatVoice.Clock(){public long now(){throw new AssertionError("send clock reached");}public void sleep(long ms){throw new AssertionError("send wait reached");}};
        denied(WechatVoice.execute(FORBIDDEN,(WechatVoice.Command)null,ID,true,clock));
        denied(WechatVoice.executeDirect(FORBIDDEN,null,null,null,ID,true,clock));
        Method finalSend=WechatVoice.class.getDeclaredMethod("sendTo",WechatWire.Read.class,String.class,String.class,String.class,String.class,WechatVoice.Clock.class,long.class);
        finalSend.setAccessible(true);
        denied((JSONObject)finalSend.invoke(null,FORBIDDEN,"wxid_fixture","本机样例","本机测试",ID,clock,1000L));
        check(apiCalls==0,"legacy/typed/direct/final helper have no API calls");
    }
    static void drafts()throws Exception {
        WechatConversationState state=new WechatConversationState(()->1000,60000);
        state.loadContacts("account-fixture","本机样例",Collections.singletonList(new ReplyInbox.Message("wxid_fixture","本机样例","",1,1,false,false)));
        check(state.selectConversation(1),"choose contact remains available");
        check(state.replaceDraft("仅本机草稿"),"local draft remains available");
        long version=state.view().revision;
        check(state.submitExplicit()==null,"state submission disabled");
        check(state.view().revision==version&&state.view().submission==null&&state.view().stage==WechatConversationState.Stage.DRAFT,"no submitted state or revision mutation");
        ConversationVoice conversation=new ConversationVoice(state);
        ConversationVoice.Sender sender=new ConversationVoice.Sender(){
            public JSONObject direct(WechatConversationState.Submission s){throw new AssertionError("direct sender reached");}
            public JSONObject original(WechatVoice.Command c,String i,String u){throw new AssertionError("original sender reached");}
        };
        JSONObject before=conversation.context();
        for(int n=0;n<3;n++) {
            JSONObject result=conversation.execute("发送",VoiceIntent.parse("发送","{\"action\":\"wechat_send_draft\"}"),ID,version,FORBIDDEN,sender);
            denied(result);
            check(before.toString().equals(conversation.context().toString()),"denied send preserves selected ID/draft/revision");
        }
        String raw="给本机样例发微信说本机测试";
        JSONObject intent=obj("action","wechat_send","recipient_span",span(raw,"本机样例"),"body_span",span(raw,"本机测试"));
        denied(conversation.execute(raw,VoiceIntent.parse(raw,intent.toString()),ID,version,FORBIDDEN,sender));
        check(apiCalls==0,"conversation denial before identity or network");
        check(state.replaceDraft("继续修改本机草稿"),"draft stays editable after denied send");
    }
    static JSONObject unpack(Bundle reply)throws Exception {
        check(reply.getString("result")!=null,"valid provider envelope");return new JSONObject(reply.getString("result"));
    }
    static Bundle args(String raw)throws Exception {
        Bundle b=new Bundle();b.putString("utterance",raw);b.putLong("deadline_elapsed",21000);return b;
    }
    static void provider()throws Exception {
        SystemClock.clock=1000;Binder.uid=123;android.content.ContentProvider.caller="com.rayneo.venus.pub";
        WechatVoiceStore.reset();WechatInbox.runs=0;WechatInbox.fixture=FORBIDDEN;
        WechatVoiceProvider provider=new WechatVoiceProvider();provider.onCreate();
        String raw="给本机样例发微信说本机测试";
        JSONObject intent=obj("action","wechat_send","recipient_span",span(raw,"本机样例"),"body_span",span(raw,"本机测试"));
        for(boolean grant:new boolean[]{true,false}) {
            WechatInbox.authorized=grant;
            denied(unpack(provider.call("execute",ID,args(raw))));
            Bundle typed=args(raw);typed.putString("intent_json",intent.toString());
            denied(unpack(provider.call("execute_typed",ID,typed)));
            typed.putLong("expected_revision",0);denied(unpack(provider.call("conversation_execute",ID,typed)));
            Bundle draft=args("发送");draft.putString("intent_json","{\"action\":\"wechat_send_draft\"}");draft.putLong("expected_revision",0);
            denied(unpack(provider.call("conversation_execute",ID,draft)));
        }
        check(WechatVoiceStore.reserves==0&&WechatVoiceStore.markers==0&&WechatVoiceStore.finishes==0,"no write journal reserve/submit/finish");
        check(WechatInbox.runs==0&&apiCalls==0,"provider send paths never enter grant/network");
        Binder.uid=999;boolean deniedCaller=false;try{provider.call("execute",ID,args(raw));}catch(SecurityException expected){deniedCaller=true;}
        check(deniedCaller,"caller authentication remains mandatory");Binder.uid=123;
        WechatInbox.authorized=true;
        WechatInbox.fixture=(name,a)->{
            check("wechat_get_connection_status".equals(name),"status uses read tool only");
            return obj("state","online","authenticated",true,"identityVerified",true);
        };
        Bundle status=new Bundle();status.putLong("deadline_elapsed",21000);
        check("online".equals(unpack(provider.call("connection_status",null,status)).getString("state")),"provider read still works");
    }
    static void transport()throws Exception {
        URL.setURLStreamHandlerFactory(protocol->"https".equals(protocol)?new URLStreamHandler(){
            protected URLConnection openConnection(URL url){sockets++;return new HttpURLConnection(url){
                public void disconnect(){}public boolean usingProxy(){return false;}public void connect(){}
                public OutputStream getOutputStream(){return new ByteArrayOutputStream();}
                public int getResponseCode(){return 200;}public String getContentType(){return "application/json";}
                public InputStream getInputStream(){return new ByteArrayInputStream("{}".getBytes(StandardCharsets.UTF_8));}
            };}
        }:null);
        WechatWire.Post post=(url,media,payload,token,version)->{
            postCalls++;JSONObject rpc=new JSONObject(payload);
            return obj("jsonrpc","2.0","id",rpc.get("id"),"result",obj("structuredContent",obj("read",true)));
        };
        for(boolean voice:new boolean[]{true,false}) {
            WechatWire.Mcp api=new WechatWire.Mcp(post,"synthetic",voice,WechatWire.PROTOCOL);
            for(String name:new String[]{"wechat_send_message","wechat_confirm_send","wechat_delete_message","wechat_list_send_whitelist"}) {
                boolean blocked=false;try{api.tool(name,obj("requireDirect",true));}catch(IOException expected){blocked=true;}
                check(blocked,"MCP tool allowlist denies write "+name);
            }
            check(api.tool("wechat_get_connection_status",obj()).getBoolean("read"),"MCP read works");
            Method rpc=WechatWire.Mcp.class.getDeclaredMethod("rpc",String.class,JSONObject.class,boolean.class);rpc.setAccessible(true);
            boolean blocked=false;try{rpc.invoke(api,"tools/call",obj("name","wechat_send_message","arguments",obj()),false);}
            catch(InvocationTargetException e){blocked=e.getCause() instanceof IOException;}
            check(blocked,"private RPC bypass still denied");
        }
        check(postCalls==2,"only two positive read fixtures reached transport");
        for(Set<String> allow:Arrays.asList(WechatWire.READ,WechatWire.VOICE)) {
            boolean immutable=false;try{allow.add("wechat_send_message");}catch(UnsupportedOperationException expected){immutable=true;}
            check(immutable,"immutable transport allowlist");
        }
        String send=obj("jsonrpc","2.0","method","tools/call","params",obj("name","wechat_send_message","arguments",obj())).toString();
        List<String> bad=Arrays.asList(send,"["+send+"]",send+send,
                obj("jsonrpc","2.0","method","tools/call","params",obj("name","wechat_send_message ")).toString(),
                obj("jsonrpc","2.0","method","tools/execute","params",obj("name","wechat_get_messages")).toString(),
                obj("jsonrpc","2.0","method","tools/call","params",obj("name","unknown_write")).toString());
        for(String payload:bad) {
            boolean blocked=false;try{WechatWire.HTTPS.call(WechatWire.RESOURCE,"application/json",payload,"synthetic",WechatWire.PROTOCOL);}catch(Exception expected){blocked=true;}
            check(blocked,"raw HTTPS RPC denied");check(sockets==0,"denied payload opens no connection");
        }
        WechatWire.HTTPS.call(WechatWire.RESOURCE,"application/json",obj("jsonrpc","2.0","method","tools/call","params",obj("name","wechat_get_connection_status","arguments",obj())).toString(),"synthetic",WechatWire.PROTOCOL);
        check(sockets==1,"positive read reaches local fake HTTP only");
        check(!URLDecoder.decode(WechatWire.authorizeUrl("client","http://127.0.0.1/test","state","verifier",true),"UTF-8").contains("wechat:send"),"new grant is read only");
        for(String scope:new String[]{WechatWire.SCOPE,"wechat:read wechat:send offline_access"}) {
            check(WechatWire.acceptsVoiceScope(scope),"cached current/legacy scope accepted for read");
            JSONObject grant=WechatWire.token((u,m,p,b,v)->obj("scope",scope,"token_type","Bearer","access_token","synthetic.access","refresh_token","synthetic.refresh","expires_in",3600),"client",true);
            check(scope.equals(grant.getString("s")),"refresh preserves exact allowed grant compatibility");
        }
        for(String scope:new String[]{"wechat:send offline_access","wechat:read wechat:admin offline_access",""}) {
            check(!WechatWire.acceptsVoiceScope(scope),"unexpected cached scope rejected");
            boolean blocked=false;try{WechatWire.token((u,m,p,b,v)->obj("scope",scope,"token_type","Bearer","access_token","synthetic.access","refresh_token","synthetic.refresh","expires_in",3600),"client",true);}catch(IOException expected){blocked=true;}
            check(blocked,"unexpected token scope rejected");
        }
    }
    public static void main(String[] args)throws Exception {
        direct();drafts();provider();transport();
        System.out.println("PASS StudyReadOnly checks="+checks+" real_network_calls=0 real_messages_sent=0");
    }
}
