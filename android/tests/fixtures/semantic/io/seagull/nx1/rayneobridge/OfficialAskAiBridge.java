// Synthetic test fixture; no vendor implementation or live account data.
package io.seagull.nx1.rayneobridge;public final class OfficialAskAiBridge {
 public static volatile int calls;public static volatile Callback callback;
 public interface Callback {void onResult(Result value);} public static final class CurrentConfig{} public static final class Metadata{}
 public static final class Result {public String requestId,errorCode,cloudCode,errorStage;public Integer nativeCode;public TypedIntent intent;
 public Result(String id,TypedIntent value,String error){requestId=id;intent=value;errorCode=error;}}
 public static final class Handle {public int cancelled;public void cancel(){cancelled++;}}
 public CurrentConfig snapshotVoiceConfig(Object c){return new CurrentConfig();}public Metadata prepareVoiceMetadata(CurrentConfig c){return new Metadata();}
 public Handle inferPrepared(String a,String id,long deadline,String context,Metadata metadata,Callback cb){calls++;callback=cb;return new Handle();}}

