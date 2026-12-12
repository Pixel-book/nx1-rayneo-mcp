// Synthetic contact IDs, names, numbers and message bodies only.
package io.seagull.nx1.display;
import java.io.IOException;import org.json.*;
public final class WechatAggregateWireTest {
 static int checks,calls;
 static void check(boolean yes,String text){checks++;if(!yes)throw new AssertionError(text);}
 static WechatWire.Post error(String code){return error("wechat_get_voice_inbox_page",code);}
 static WechatWire.Post error(String tool,String code){return (url,media,body,bearer,protocol)->{
  calls++;JSONObject request=new JSONObject(body);
  check(request.getString("method").equals("tools/call")&&request.getJSONObject("params").getString("name").equals(tool),"fixed aggregate endpoint only");
  return WechatWire.obj("jsonrpc","2.0","id",request.getInt("id"),"result",WechatWire.obj("isError",true,"structuredContent",WechatWire.obj("error",code,"message","PRIVATE_REMOTE_TEXT")));
 };}
 public static void main(String[] args)throws Exception {
  for(String code:new String[]{"voice_inbox_timeout","voice_inbox_account_unverified","voice_inbox_access_revoked","voice_inbox_cursor_expired","voice_inbox_invalid_cursor","voice_inbox_source_unavailable","PRIVATE_UNKNOWN"}) {
   WechatWire.Mcp api=new WechatWire.Mcp(error(code),"stub",true,WechatWire.PROTOCOL);int before=calls;
   try{api.tool("wechat_get_voice_inbox_page",new JSONObject());throw new AssertionError();}
   catch(IOException failure){check(failure.getMessage().equals(code.startsWith("voice_inbox_")?code:"tool_failed"),"only recognized fixed failure code crosses boundary");
    check(!failure.toString().contains("PRIVATE_")&&calls==before+1,"no arbitrary message and no automatic retry");}
  }
  int before=calls;WechatWire.Mcp read=new WechatWire.Mcp(error("unused"),"stub",false,WechatWire.PROTOCOL);
  try{read.tool("wechat_get_voice_inbox_page",new JSONObject());throw new AssertionError();}catch(IOException expected){check(calls==before,"phone UI read client not silently expanded by voice capability");}
  for(String code:new String[]{"voice_contacts_timeout","voice_contacts_account_unverified","voice_contacts_access_revoked","voice_contacts_source_unavailable","voice_contacts_invalid_query","PRIVATE_UNKNOWN"}) {
   WechatWire.Mcp api=new WechatWire.Mcp(error("wechat_get_voice_contact_candidates",code),"stub",true,WechatWire.PROTOCOL);before=calls;
   try{api.tool("wechat_get_voice_contact_candidates",new JSONObject());throw new AssertionError();}
   catch(IOException failure){check(failure.getMessage().equals(code.startsWith("voice_contacts_")?code:"tool_failed"),"known contact code only");
    check(!failure.toString().contains("PRIVATE_")&&calls==before+1,"contact failure prose not exposed or retried");}
  }
  before=calls;try{read.tool("wechat_get_voice_contact_candidates",new JSONObject());throw new AssertionError();}
  catch(IOException expected){check(calls==before,"non-voice local allowlist not expanded to contact candidates");}
  System.out.println("PASS aggregate wire checks="+checks+" actual_network=0 sends=0");
 }
}
