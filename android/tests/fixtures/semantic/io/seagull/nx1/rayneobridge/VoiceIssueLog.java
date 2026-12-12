// Synthetic test fixture; no vendor implementation or live account data.
package io.seagull.nx1.rayneobridge;final class VoiceIssueLog {
 static int calls;static boolean failure(String code){return code!=null&&(code.startsWith("semantic_")||code.equals("query_timeout"));}
 static void record(android.content.Context c,String turn,String code,String utterance,String display,org.json.JSONObject timing){calls++;}
 static org.json.JSONObject status(){return new org.json.JSONObject().put("calls",calls);}}

