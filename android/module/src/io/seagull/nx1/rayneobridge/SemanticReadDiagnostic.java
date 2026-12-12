package io.seagull.nx1.rayneobridge;

import android.os.SystemClock;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONObject;

/** DUMP-gated fixed synthetic classifier samples. Never calls an executor or renders a reply. */
final class SemanticReadDiagnostic {
    private static final String[] TEXTS={
        "帮我找一下文件传输助手", "我想给文件传输助手发消息", "找一下示例联系人甲",
        "找读音差不多的联系人", "第二个", "先不要发，找一下文件传输助手", "示例联系人乙", "内容是我明天晚一点到"
    };
    private static final String PAGE="{\"stage\":\"CANDIDATES\",\"candidate_count\":3,\"candidate_numbers\":[1,2,3],"
        +"\"has_selected\":false,\"has_draft\":false,\"has_suggestions\":false,\"has_pending_recipient\":true}";
    private static final String SELECTED="{\"stage\":\"DICTATING\",\"candidate_count\":0,\"candidate_numbers\":[],"
        +"\"has_selected\":true,\"has_draft\":false,\"has_suggestions\":false,\"has_pending_recipient\":false}";
    private static final AtomicReference<Run> ACTIVE=new AtomicReference<>();
    private static final ConcurrentHashMap<Integer,Boolean> ATTEMPTED=new ConcurrentHashMap<>();
    private static volatile String latest="{\"state\":\"not_started\",\"tool_calls\":0,\"sends\":0}";
    private static final class Run {
        final int number;
        final long started=SystemClock.elapsedRealtime();
        final AtomicBoolean cancelled=new AtomicBoolean(),finished=new AtomicBoolean();
        volatile OfficialAskAiBridge.Handle handle;
        Run(int n){number=n;}
    }
    private SemanticReadDiagnostic(){}
    static JSONObject start(int number) throws Exception {
        if(number<1 || number>TEXTS.length)throw new IllegalArgumentException("invalid_diagnostic_case");
        Run run=new Run(number);
        if(!ACTIVE.compareAndSet(null,run))return new JSONObject().put("state","busy");
        if(ATTEMPTED.containsKey(number)){ACTIVE.compareAndSet(run,null);return new JSONObject().put("state","already_attempted");}
        latest=entry(run,"starting","","").toString();
        Thread worker=new Thread(()->run(run),"NX1-Semantic-read-diagnostic");
        worker.setDaemon(true);
        try{worker.start();}catch(RuntimeException unavailable){finish(run,"unavailable","","");}
        return new JSONObject().put("state","accepted").put("case",number);
    }
    static JSONObject status() throws Exception {return new JSONObject(latest);}
    static void cancelForOriginal(){
        Run run=ACTIVE.get();
        if(run==null)return;
        run.cancelled.set(true);
        OfficialAskAiBridge.Handle handle=run.handle;
        if(handle!=null)handle.cancel();
        finish(run,"cancelled","","");
    }
    private static void run(Run run){
        try{
            OfficialAskAiBridge owner=OfficialSemanticRuntime.bridge();
            if(run.cancelled.get())return;
            if(owner==null || !owner.hasMetadata()){finish(run,"metadata_unavailable","","");return;}
            if(!OfficialSemanticRuntime.isIdle(owner) || VoiceSemantic.status().optInt("pending",0)>0){
                finish(run,"original_busy","","");return;
            }
            if(run.cancelled.get())return;
            if(ATTEMPTED.putIfAbsent(run.number,Boolean.TRUE)!=null){finish(run,"already_attempted","","");return;}
            String raw=TEXTS[run.number-1];
            String id=WechatVoiceClient.requestId("nx1-synthetic-classifier-033","fixed-fixture",Integer.toString(run.number),raw);
            OfficialAskAiBridge.Handle handle=owner.infer(raw,id,SystemClock.elapsedRealtime()+8000L,run.number==8?SELECTED:PAGE,result->{
                if(run.cancelled.get()){finish(run,"cancelled","","");return;}
                if(result==null || !id.equals(result.requestId)){finish(run,"invalid_reply","","");return;}
                if(result.errorCode!=null){finish(run,"model_failed","",fixed(result.errorCode));return;}
                if(result.intent==null){finish(run,"invalid_reply","","");return;}
                try{
                    if(!VoiceIntent.validateAsr(raw).equals(result.intent.asrSha256)){finish(run,"invalid_reply","","");return;}
                    finish(run,"classified",fixed(result.intent.action),fixed(result.intent.reason));
                }catch(Exception invalid){finish(run,"invalid_reply","","");}
            });
            run.handle=handle;
            if(run.cancelled.get() && handle!=null)handle.cancel();
        }catch(RuntimeException | LinkageError unavailable){finish(run,"unavailable","","");}
    }
    private static String fixed(String value){return value!=null && value.matches("[a-z_]{1,60}")?value:"";}
    private static JSONObject entry(Run run,String state,String action,String reason){
        JSONObject value=new JSONObject();
        try{value.put("case",run.number).put("state",state).put("action",action).put("reason",reason)
            .put("elapsed_ms",Math.max(0,SystemClock.elapsedRealtime()-run.started)).put("tool_calls",0).put("sends",0)
            .put("synthetic_context",true).put("lens_rendered",false);}catch(Exception impossible){}
        return value;
    }
    private static void finish(Run run,String state,String action,String reason){
        if(!run.finished.compareAndSet(false,true))return;
        if(ACTIVE.get()==run){latest=entry(run,state,action,reason).toString();ACTIVE.compareAndSet(run,null);}
    }
}
