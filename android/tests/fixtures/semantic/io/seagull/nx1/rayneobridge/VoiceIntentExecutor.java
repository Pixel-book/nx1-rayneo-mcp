// Synthetic test fixture; no vendor implementation or live account data.
package io.seagull.nx1.rayneobridge;import org.json.JSONObject;
final class VoiceIntentExecutor {interface Guard {boolean active();void model(OfficialAskAiBridge.Handle h);}
 static volatile boolean enabled,requestFollowup;static volatile long seenRevision;static volatile int calls;static volatile String action;
 static JSONObject execute(android.content.Context c,String s,String d,int r,String a,TypedIntent i,long revision,long deadline,Guard g){
 if(!enabled)throw new AssertionError("No tools in lock test");calls++;seenRevision=revision;action=i.action;if(requestFollowup)g.model(new OfficialAskAiBridge.Handle());android.os.SystemClock.time+=23;
 return new JSONObject().put("idempotencyKey",WechatVoiceClient.requestId(s,d,r,a)).put("sent",JSONObject.NULL).put("state","waiting_replies")
 .put("display_text","LOCAL_REPLY").put("chatId","").put("approvalId","");}}

