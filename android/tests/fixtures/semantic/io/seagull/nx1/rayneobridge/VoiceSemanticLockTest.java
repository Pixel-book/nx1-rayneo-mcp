package io.seagull.nx1.rayneobridge;
import android.os.*;
import com.rayneo.airuntime.controller.NlpResult;
import de.robv.android.xposed.XC_MethodHook.MethodHookParam;
import java.lang.reflect.*;
import java.lang.management.ManagementFactory;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.*;
import org.json.*;

/** No phone/model/network: actual production lock and callback code, real JVM monitor cycle. */
public final class VoiceSemanticLockTest {
 static final Object HOST_LOCK=new Object();static Object stateLock;
 static final Looper CALLBACK=new Looper("native_cb");
 static final AtomicInteger heldCalls=new AtomicInteger(),nativeCalls=new AtomicInteger();
 static final CountDownLatch nativeEntered=new CountDownLatch(1);
 static int checks;static volatile boolean barrier;
 static void check(boolean yes,String why){checks++;if(!yes)throw new AssertionError(why);}
 static Field field(Class<?> owner,String name)throws Exception{Field f=owner.getDeclaredField(name);f.setAccessible(true);return f;}
 static void set(String name,Object value)throws Exception{field(VoiceSemantic.class,name).set(null,value);}
 static Object call(String name,Class<?>[] types,Object...args)throws Exception {
  Method m=VoiceSemantic.class.getDeclaredMethod(name,types);m.setAccessible(true);
  try{return m.invoke(null,args);}catch(InvocationTargetException e){if(e.getCause() instanceof Exception)throw (Exception)e.getCause();throw new AssertionError(e.getCause());}
 }
 public enum Link {RAYCLAW}
 public static final class Store {public Link h(){return Link.RAYCLAW;}}
 public static final class Manager {public String y="fixture-dialog";public boolean z=true;public NativeListener R;public Store a=new Store();public Object G=new Object();}
 public static final class Answer {final String text;Answer(String t){text=t;}public String getText(){return text;}public boolean isFinal(){return true;}}
 public static final class Payload {final String sid,text;Payload(String s,String t){sid=s;text=t;}public String getSid(){return sid;}public Answer getAnswer(){return new Answer(text);}}
 public static final class NativeListener {
  public Manager a;public Runnable onReply;public final List<String> order=new ArrayList<>();public final List<NlpResult> frames=new ArrayList<>();
  void observe(String event){nativeCalls.incrementAndGet();if(Thread.holdsLock(stateLock))heldCalls.incrementAndGet();
   check(Looper.myLooper()==CALLBACK,"original callback stays on its original looper");if(barrier)nativeEntered.countDown();}
  public void onNlpResult(NlpResult frame)throws Exception {
   observe("nlp");synchronized(HOST_LOCK) {
    order.add(frame.getCommand()==null?"nlp":"command");frames.add(frame);
    if("LOCAL_REPLY".equals(frame.getAnswer())) {
     MethodHookParam p=new MethodHookParam();p.args=new Object[]{null,new Payload(a.y,frame.getAnswer())};
     call("before",new Class<?>[]{String.class,MethodHookParam.class},"payload",p);
    }
    if(onReply!=null)onReply.run();
   }
  }
  public void onResponseComplete(){observe("complete");synchronized(HOST_LOCK){order.add("complete");}}
 }
 static final class Setup {Object record,pending;Class<?> recordType,pendingType;Manager manager;NativeListener listener;String asr="查询微信连接",id;}
 static NlpResult frame(String answer){NlpResult f=new NlpResult();f.setDialogId("fixture-dialog");f.setSessionId("fixture-session");f.setRound(1);
  f.setQuery("查询微信连接");f.setAnswer(answer);f.setSpoken(answer);f.setRawData("PRIVATE_BODY");return f;}
 static Setup setup(int frames)throws Exception {
  stateLock=field(VoiceSemantic.class,"LOCK").get(null);heldCalls.set(0);nativeCalls.set(0);Looper.bind(CALLBACK);
  Setup s=new Setup();s.manager=new Manager();s.listener=new NativeListener();s.listener.a=s.manager;s.manager.R=s.listener;
  set("installation","installed");set("context",new android.content.Context());
  set("parentField",field(NativeListener.class,"a"));set("dialogField",field(Manager.class,"y"));set("runningField",field(Manager.class,"z"));
  set("listenerField",field(Manager.class,"R"));set("configStoreField",field(Manager.class,"a"));set("currentConfigField",field(Manager.class,"G"));
  set("linkMethod",Store.class.getMethod("h"));set("nlpMethod",NativeListener.class.getMethod("onNlpResult",NlpResult.class));
  set("completeMethod",NativeListener.class.getMethod("onResponseComplete"));
  s.recordType=Class.forName(VoiceSemantic.class.getName()+"$Record");s.pendingType=Class.forName(VoiceSemantic.class.getName()+"$Pending");
  Constructor<?> rc=s.recordType.getDeclaredConstructor(Object.class,Object.class,long.class,String.class,String.class,String.class,String.class,Looper.class);rc.setAccessible(true);
  s.record=rc.newInstance(s.listener,s.manager,1L,s.asr,"fixture-session",s.manager.y,"RAYCLAW",CALLBACK);
  field(s.recordType,"inferId").set(s.record,WechatVoiceClient.requestId("fixture-session",s.manager.y,"asr",s.asr));
  field(s.recordType,"inference").set(s.record,new OfficialAskAiBridge.Handle());
  s.id=WechatVoiceClient.requestId("fixture-session",s.manager.y,1,s.asr);
  Constructor<?> pc=s.pendingType.getDeclaredConstructor(s.recordType,int.class,String.class,String.class,Object.class);pc.setAccessible(true);
  s.pending=pc.newInstance(s.record,1,s.manager.y,s.id,frame("ORIGINAL_0"));field(s.recordType,"pending").set(s.record,s.pending);
  List<Object> buffered=(List<Object>)field(s.pendingType,"frames").get(s.pending);
  for(int i=0;i<frames;i++)buffered.add(frame("ORIGINAL_"+i));
  Map<Object,Object> records=(Map<Object,Object>)field(VoiceSemantic.class,"records").get(null);records.clear();records.put(s.listener,s.record);return s;
 }
 static void unsupported(Setup s)throws Exception {
  String id=(String)field(s.recordType,"inferId").get(s.record);
  OfficialAskAiBridge.Result r=new OfficialAskAiBridge.Result(id,VoiceIntent.parse(s.asr,"{\"action\":\"unsupported\"}"),null);
  call("classified",new Class<?>[]{s.recordType,OfficialAskAiBridge.Result.class},s.record,r);
 }
 static void deadlock(boolean baseline)throws Exception {
  Setup s=setup(1);barrier=true;AtomicReference<Throwable> error=new AtomicReference<>();CountDownLatch passed=new CountDownLatch(1),callbackDone=new CountDownLatch(1);
  Thread nativeCallback=new Thread(()->{Looper.bind(CALLBACK);try{unsupported(s);}catch(Throwable e){error.set(e);}finally{callbackDone.countDown();}},"fixture-native_cb");nativeCallback.setDaemon(true);
  Thread ui=new Thread(()->{Looper.bind(Looper.getMainLooper());try{synchronized(HOST_LOCK){nativeCallback.start();
    if(!nativeEntered.await(3,TimeUnit.SECONDS))throw new AssertionError("native callback never reached host lock");
    VoiceSemantic.status();passed.countDown();}}catch(Throwable e){error.set(e);}},"fixture-main-host-owner");ui.setDaemon(true);ui.start();
  boolean completed=passed.await(2,TimeUnit.SECONDS);long[] cycle=ManagementFactory.getThreadMXBean().findDeadlockedThreads();
  if(baseline){check(!completed&&cycle!=null&&cycle.length>=2,"old actual classified/fallback produces real monitor deadlock");
   check(heldCalls.get()==1,"old original NLP invoked while holding Semantic lock");System.out.println("PASS baseline reproduced classified/fallback host-lock inversion; actual_deadlocked_threads="+cycle.length);}
  else {check(completed,"new actual classified/fallback must not deadlock with host owner");check(callbackDone.await(2,TimeUnit.SECONDS),"callback finishes after host released");
   if(error.get()!=null)throw new AssertionError(error.get());check(cycle==null&&heldCalls.get()==0,"no monitor cycle and original NLP outside Semantic lock");
   check(s.listener.frames.size()==1&&s.listener.frames.get(0).getAnswer().equals("ORIGINAL_0"),"fallback exactly once and original contents preserved");
   System.out.println("PASS deadlock regression checks="+checks+" original_nlp_calls="+nativeCalls.get()+" held_state_lock="+heldCalls.get());}
 }
 static void context()throws Exception {
  JSONObject privateContext=new JSONObject().put("stage","CANDIDATES").put("account_scope","PRIVATE_ACCOUNT")
   .put("draft","PRIVATE_DRAFT").put("recipient_query","PRIVATE_PERSON").put("messages",new JSONArray().put("PRIVATE_BODY"))
   .put("selected",new JSONObject().put("chatId","PRIVATE_ID")).put("suggestions",new JSONArray().put("PRIVATE_FIRST").put("PRIVATE_SECOND"))
   .put("candidates",new JSONArray().put(new JSONObject().put("number",4).put("chatId","PRIVATE_ID4").put("label","PRIVATE_NAME").put("text","PRIVATE_TEXT"))
    .put(new JSONObject().put("number",5).put("chatId","PRIVATE_ID5")))
   .put("pagination",new JSONObject().put("mode","pending").put("shown_count",5).put("page_start",4).put("page_end",5).put("has_more",true)
    .put("scan_complete",false).put("cursor","PRIVATE_CURSOR").put("endpoint","PRIVATE_ENDPOINT"));
  JSONObject result=VoiceSemantic.classificationContext(privateContext);
  check(result.getJSONArray("candidate_numbers").toString().equals("[4,5]"),"global candidate numbers preserved, not renumbered one/two");
  check(result.getInt("candidate_count")==2,"count matches routable candidates");JSONObject p=result.getJSONObject("pagination");
  check(p.getString("mode").equals("pending")&&p.getInt("shown_count")==5,"mode and shown range survive routing sanitizer");
  check(p.getBoolean("has_more")&&!p.getBoolean("scan_complete"),"incomplete scan state survives routing sanitizer");
  check(!result.toString().contains("PRIVATE_"),"names, IDs, messages, drafts, suggestions, cursors and endpoints not exposed");
  check(result.getBoolean("has_selected")&&result.getBoolean("has_draft")&&result.getBoolean("has_suggestions")&&result.getBoolean("has_pending_recipient"),"only safe context-presence flags preserved");
  privateContext.getJSONObject("pagination").put("has_previous",true).put("page_number",2).put("loaded_pages",3).put("scan_complete",true);
  p=VoiceSemantic.classificationContext(privateContext).getJSONObject("pagination");
  check(p.getBoolean("has_more")&&p.getBoolean("scan_complete")&&p.getBoolean("has_previous"),"fully scanned source may still have forward and backward historical pages");
  check(p.getInt("page_number")==2&&p.getInt("loaded_pages")==3,"bounded history metadata survives routing sanitizer");
  privateContext.getJSONObject("pagination").put("page_number",301);
  check(!VoiceSemantic.classificationContext(privateContext).getJSONObject("pagination").has("page_number"),"invalid history metadata omitted without changing valid basic page");
  privateContext.put("candidates",new JSONArray().put(new JSONObject().put("number",300)));privateContext.getJSONObject("pagination").put("shown_count",300).put("page_start",300).put("page_end",300);
  check(VoiceSemantic.classificationContext(privateContext).getJSONArray("candidate_numbers").toString().equals("[300]"),"largest supported absolute number survives");
  check(VoiceSemantic.classificationContext(null)==null,"missing context remains missing");
  check(VoiceSemantic.status().getInt("implementation_version")==34,"status proves executing implementation 34 rather than installed APK only");
  System.out.println("PASS actual classificationContext checks="+checks+" private_fields_leaked=0");
 }
 static void render()throws Exception {
  Setup s=setup(1);field(s.recordType,"intent").set(s.record,VoiceIntent.parse(s.asr,"{\"action\":\"wechat_status\"}"));
  field(s.recordType,"completionState").setInt(s.record,1);field(s.pendingType,"executionStarted").setBoolean(s.pending,true);
  JSONObject answer=new JSONObject().put("idempotencyKey",s.id).put("sent",JSONObject.NULL).put("state","wechat_status").put("display_text","LOCAL_REPLY").put("chatId","").put("approvalId","");
  call("finish",new Class<?>[]{s.pendingType,JSONObject.class},s.pending,answer);
  check(s.listener.order.equals(Arrays.asList("nlp","complete")),"local reply precedes exactly one held completion on same looper");
  check(heldCalls.get()==0&&nativeCalls.get()==2,"render and completion both leave Semantic lock before original host call");
  check(s.listener.frames.get(0).getRawData().isEmpty(),"local reply strips unrelated original raw payload");
  call("finish",new Class<?>[]{s.pendingType,JSONObject.class},s.pending,answer);
  check(nativeCalls.get()==2,"late repeated finish cannot replay native reply or completion");
  System.out.println("PASS actual render/completion regression checks="+checks+" original_calls="+nativeCalls.get());
 }
 static void stale()throws Exception {
  Setup s=setup(3);field(s.recordType,"completionState").setInt(s.record,1);final Object[] replacement={null};
  s.listener.onReply=()->{try {
   VoiceSemantic.invalidate(s.listener);s.manager.y="new-dialog";s.listener.onReply=null;
   Constructor<?> c=s.recordType.getDeclaredConstructor(Object.class,Object.class,long.class,String.class,String.class,String.class,String.class,Looper.class);c.setAccessible(true);
   replacement[0]=c.newInstance(s.listener,s.manager,2L,"新问题","new-session",s.manager.y,"RAYCLAW",CALLBACK);
   ((Map<Object,Object>)field(VoiceSemantic.class,"records").get(null)).put(s.listener,replacement[0]);
  }catch(Exception e){throw new AssertionError(e);}};unsupported(s);
  check(s.listener.frames.size()==1,"lifecycle invalidation during replay drops remaining old frames");
  check(heldCalls.get()==0&&nativeCalls.get()==1,"stale frame guard preserves lock release and at-most-once behavior");
  check(((Map<?,?>)field(VoiceSemantic.class,"records").get(null)).get(s.listener)==replacement[0],"old deferred cleanup cannot remove a reentrant new round");
  check(!s.listener.order.contains("complete"),"held completion of cancelled old round cannot close new round");
  System.out.println("PASS stale deferred callback checks="+checks);
 }
 static MethodHookParam hook(Setup s,String name,Object...args)throws Exception {
  MethodHookParam p=new MethodHookParam();p.thisObject=s.listener;p.args=args;call("before",new Class<?>[]{String.class,MethodHookParam.class},name,p);return p;
 }
 static void command()throws Exception {
  Setup s=setup(2);NlpResult command=frame("NATIVE_COMMAND");command.setCommand(new com.rayneo.airuntime.controller.NlpCommand());
  MethodHookParam p=hook(s,"nlp",command);
  check(!p.returnEarly,"same-round original command is not swallowed");
  check(s.listener.frames.size()==2&&s.listener.frames.get(0).getAnswer().equals("ORIGINAL_0")&&s.listener.frames.get(1).getAnswer().equals("ORIGINAL_1"),"buffered original frames flushed before original command is allowed through");
  if(!p.returnEarly)s.listener.onNlpResult(command);
  check(s.listener.order.equals(Arrays.asList("nlp","nlp","command")),"native command stays after both buffered text frames");
  MethodHookParam completion=hook(s,"complete");if(!completion.returnEarly)s.listener.onResponseComplete();
  check(Collections.frequency(s.listener.order,"complete")==1&&heldCalls.get()==0,"command completion once and every native exit lock-free");
  System.out.println("PASS native command ordering checks="+checks);
 }
 static void completion()throws Exception {
  for(boolean expired:new boolean[]{false,true}) {
   Setup s=setup(2);field(s.pendingType,"expired").setBoolean(s.pending,expired);
   MethodHookParam p=hook(s,"complete");check(p.returnEarly,"held or expired pending reply owns completion callback");
   if(!expired){check(s.listener.order.isEmpty(),"nonexpired early completion held until classification");unsupported(s);}
   check(s.listener.order.equals(Arrays.asList("nlp","nlp","complete")),"buffered originals precede exactly one held completion");
   MethodHookParam duplicate=hook(s,"complete");if(!duplicate.returnEarly)s.listener.onResponseComplete();
   check(Collections.frequency(s.listener.order,"complete")==1&&heldCalls.get()==0,"duplicate complete cannot repeat closure, native exits lock-free");
  }
  System.out.println("PASS held/expired completion ordering checks="+checks);
 }
 static void cleanup()throws Exception {
  Setup s=setup(2);Map<Object,Object> records=(Map<Object,Object>)field(VoiceSemantic.class,"records").get(null);records.clear();
  hook(s,"asr",s.asr,true,"fixture-session");s.record=records.get(s.listener);check(s.record!=null,"actual ASR installs cleanup callback");
  long stop=System.nanoTime()+TimeUnit.SECONDS.toNanos(2);
  while(VoiceSemantic.status().getInt("workers_active")>0&&System.nanoTime()<stop)Thread.yield();
  field(s.recordType,"classificationDone").setBoolean(s.record,true);
  field(s.recordType,"intent").set(s.record,VoiceIntent.parse(s.asr,"{\"action\":\"wechat_status\"}"));
  field(s.recordType,"completionState").setInt(s.record,1);
  Constructor<?> pc=s.pendingType.getDeclaredConstructor(s.recordType,int.class,String.class,String.class,Object.class);pc.setAccessible(true);
  s.pending=pc.newInstance(s.record,1,s.manager.y,s.id,frame("ORIGINAL_0"));field(s.recordType,"pending").set(s.record,s.pending);
  List<Object> frames=(List<Object>)field(s.pendingType,"frames").get(s.pending);frames.add(frame("ORIGINAL_0"));frames.add(frame("ORIGINAL_1"));
  check(field(s.recordType,"cleanup").get(s.record) instanceof Runnable,"cleanup is actual production runnable");
  SystemClock.time+=20001;Handler.drain();
  check(s.listener.order.equals(Arrays.asList("nlp","nlp","complete")),"twenty-second cleanup replays original frames then completion before disposal");
  check(!records.containsKey(s.listener)&&heldCalls.get()==0,"terminal cleanup removes old record after lock-free host effects");
  System.out.println("PASS actual timed cleanup ordering checks="+checks);
 }
 static JSONObject navigationContext() {
  return new JSONObject().put("revision",7L).put("stage","CANDIDATES").put("account_scope","stickos.wechat.fixture")
   .put("selected",JSONObject.NULL).put("draft","").put("recipient_query","").put("suggestions",new JSONArray())
   .put("candidates",new JSONArray().put(new JSONObject().put("number",4)).put(new JSONObject().put("number",5)).put(new JSONObject().put("number",6)))
   .put("pagination",new JSONObject().put("mode","pending").put("has_more",true).put("scan_complete",false)
    .put("shown_count",6).put("page_start",4).put("page_end",6).put("has_previous",true).put("page_number",2).put("loaded_pages",2));
 }
 static void awaitWorkers()throws Exception {
  long end=System.nanoTime()+TimeUnit.SECONDS.toNanos(3);
  while(VoiceSemantic.status().getInt("workers_active")>0&&System.nanoTime()<end)Thread.yield();
  check(VoiceSemantic.status().getInt("workers_active")==0,"bounded real worker returned");Handler.drain();
 }
 static Setup route(String raw,JSONObject context)throws Exception {
  Setup s=setup(0);s.asr=raw;((Map<?,?>)field(VoiceSemantic.class,"records").get(null)).clear();
  OfficialAskAiBridge.calls=0;OfficialAskAiBridge.callback=null;WechatVoiceClient.contextCalls=0;WechatVoiceClient.snapshot=context;
  hook(s,"asr",raw,true,"fixture-session");
  long stop=System.nanoTime()+TimeUnit.SECONDS.toNanos(3);while(WechatVoiceClient.contextCalls==0&&System.nanoTime()<stop)Thread.yield();
  awaitWorkers();
  s.record=((Map<?,?>)field(VoiceSemantic.class,"records").get(null)).get(s.listener);
  check(s.record!=null&&WechatVoiceClient.contextCalls==1,"actual before/onAsr reads one context snapshot");return s;
 }
 static void navigation()throws Exception {
  String[][] cases={{"下一页","wechat_next_page"},{"继续查。","wechat_next_page"},{"还有谁","wechat_next_page"},
   {"上一页","wechat_previous_page"},{"回去上一页","wechat_previous_page"},{"回到上一页","wechat_previous_page"},{"前一页","wechat_previous_page"},{"翻到下一页","wechat_next_page"},
   {"选第4个","wechat_select"},{"第一位","wechat_select"},{"选择第六个","wechat_select"},{"重复一遍","wechat_repeat"}};
  for(String[] pair:cases) {
   Setup s=route(pair[0],navigationContext());
   TypedIntent intent=(TypedIntent)field(s.recordType,"intent").get(s.record);
   check(OfficialAskAiBridge.calls==0&&intent!=null&&intent.action.equals(pair[1]),"known navigation bypasses classifier only with valid context");
   check(field(s.recordType,"conversationRevision").getLong(s.record)==7&&!intent.isSendAuthorized(),"context revision and no-send contract retained");
  }
  OfficialSemanticRuntime.available=false;Setup s=route("下一页",navigationContext());OfficialSemanticRuntime.available=true;
  check(field(s.recordType,"intent").get(s.record)!=null&&OfficialAskAiBridge.calls==0,"existing list navigation works without model metadata");
  VoiceIntentExecutor.enabled=true;VoiceIntentExecutor.calls=0;
  NlpResult nativeFrame=frame("ORIGINAL_WAITING");nativeFrame.setQuery(s.asr);
  MethodHookParam p=hook(s,"nlp",nativeFrame);check(p.returnEarly,"local navigation still requires bound original NLP context");
  hook(s,"complete");awaitWorkers();
  check(VoiceIntentExecutor.calls==1&&VoiceIntentExecutor.seenRevision==7&&"wechat_next_page".equals(VoiceIntentExecutor.action),"actual executor receives unchanged revision once");
  check(s.listener.order.equals(Arrays.asList("nlp","complete"))&&heldCalls.get()==0,"fast route returns through real lock-free render/completion chain");
  JSONArray timings=VoiceSemantic.status().getJSONArray("recent_timings");JSONObject last=timings.getJSONObject(timings.length()-1);
  check(timings.length()<=8&&last.getString("route").equals("local_navigation")&&last.getString("intent_classifier_state").equals("not_run"),"bounded timing ring identifies local route without pretending a model call");
  check(!last.getBoolean("followup_model_requested"),"plain next-page has no reply-generation model request");
  check(last.getLong("context_ms")==17&&last.getLong("classifier_ms")==0&&last.getLong("executor_ms")==23&&last.getLong("total_ms")>=40,"actual monotonic stages include context and executor");
  check(last.getString("inference_tag").matches("[a-f0-9]{16}")&&last.getString("execution_tag").equals(WechatVoiceClient.requestId("fixture-session",s.manager.y,1,s.asr).substring(3,19)),"bounded inference and executor hashes correlate distinct timing sources");
  check(!timings.toString().contains("下一页")&&!timings.toString().contains("PRIVATE_")&&!timings.toString().contains("stickos.wechat"),"diagnostics contain no utterance/account/content");
  s=route("选第4个",navigationContext());VoiceIntentExecutor.requestFollowup=true;
  NlpResult selection=frame("ORIGINAL_WAITING");selection.setQuery(s.asr);hook(s,"nlp",selection);awaitWorkers();
  timings=VoiceSemantic.status().getJSONArray("recent_timings");last=timings.getJSONObject(timings.length()-1);
  check(last.getString("intent_classifier_state").equals("not_run")&&last.getBoolean("followup_model_requested"),"local selection can truthfully report a later reply-generation model request");
  s=route("上一页",navigationContext());VoiceIntentExecutor.calls=0;VoiceIntentExecutor.requestFollowup=false;
  NlpResult previous=frame("ORIGINAL_WAITING");previous.setQuery(s.asr);hook(s,"nlp",previous);hook(s,"complete");awaitWorkers();
  check(VoiceIntentExecutor.calls==1&&VoiceIntentExecutor.action.equals("wechat_previous_page")&&VoiceIntentExecutor.seenRevision==7,"previous passes actual onAsr NLP executor path with source revision");
  check(s.listener.order.equals(Arrays.asList("nlp","complete"))&&heldCalls.get()==0,"previous preserves unlocked same-round reply/completion");
  JSONObject contact=navigationContext();contact.remove("pagination");
  contact.put("recipient_query","PRIVATE_QUERY").put("candidates",new JSONArray()
    .put(new JSONObject().put("number",1)).put(new JSONObject().put("number",2)).put(new JSONObject().put("number",3)));
  for(String stage:new String[]{"CANDIDATES","RECIPIENT_PENDING"})for(String draft:new String[]{"","PRIVATE_BODY"}) {
   JSONObject chosen=new JSONObject(contact.toString()).put("stage",stage).put("draft",draft);
   s=route("选第二个",chosen);
   TypedIntent intent=(TypedIntent)field(s.recordType,"intent").get(s.record);
   check(OfficialAskAiBridge.calls==0&&intent!=null&&"wechat_select".equals(intent.action)&&!intent.isSendAuthorized(),"shown contact choice needs no model or send even with preserved draft");
   check(new JSONObject(VoiceIntent.encode(intent)).getInt("number")==2,"contact choice retains displayed number");
  }
  for(String phrase:new String[]{"第四个","发送第二个","不要第二个","他说选第二个"}) {
   route(phrase,contact);check(OfficialAskAiBridge.calls==1,"unshown, sending, negated and quoted contact selections are not local choices");
  }
  JSONObject selectedContact=new JSONObject(contact.toString()).put("stage","SELECTED").put("selected",new JSONObject());
  route("第二个",selectedContact);check(OfficialAskAiBridge.calls==1,"selected recipient cannot accidentally switch via old contact numbers");
  s=route("第三个",contact);VoiceIntentExecutor.calls=0;
  NlpResult contactFrame=frame("ORIGINAL_WAITING");contactFrame.setQuery(s.asr);
  hook(s,"nlp",contactFrame);hook(s,"complete");awaitWorkers();
  check(VoiceIntentExecutor.calls==1&&"wechat_select".equals(VoiceIntentExecutor.action),"contact number runs the original-round executor once");
  check(s.listener.order.equals(Arrays.asList("nlp","complete"))&&heldCalls.get()==0,"contact selection returns without reintroducing the callback lock cycle");
  System.out.println("PASS actual before/onAsr navigation checks="+checks);
 }
 static void natural()throws Exception {
  for(String raw:new String[]{"不要下一页","不要上一页","他说上一页","“上一页”","上一页然后发送","回到刚才那一页","我不是要发消息，是想看看之前那页","他说下一页","“下一页”","下一页然后发送","先查微信再发给他","帮我看看还有哪些微信等我处理", "第七个", "选301", "发送", "继续查那个人"}) {
   Setup s=route(raw,navigationContext());
   check(OfficialAskAiBridge.calls==1&&!field(s.recordType,"classificationDone").getBoolean(s.record),"negation/quote/multiple-actions/natural speech continue through semantic classifier");
  }
  for(JSONObject invalid:new JSONObject[]{null,navigationContext().put("revision",-1),navigationContext().put("stage","EXPIRED"),
    navigationContext().put("account_scope",""),navigationContext().put("selected",new JSONObject()).put("draft","PRIVATE_DRAFT")}) {
   route("下一页",invalid);check(OfficialAskAiBridge.calls==1,"missing expired or conflicting context does not use local navigation");
   route("上一页",invalid);check(OfficialAskAiBridge.calls==1,"previous also requires live nonconflicting list context does not use local navigation");
  }
  JSONObject suggestion=navigationContext().put("stage","SUGGESTIONS").put("selected",new JSONObject()).put("suggestions",new JSONArray().put("A").put("B"));
  for(int n:new int[]{1,2,3,4}) {
   Setup s=route("选第"+n+"条",suggestion);
   check((n<=3?OfficialAskAiBridge.calls==0:OfficialAskAiBridge.calls==1),"reply options remain one two three instead of global candidates");
  }
  Setup s=route("请看看今天等我回复的微信",navigationContext());
  String id=(String)field(s.recordType,"inferId").get(s.record);SystemClock.time+=125;
  OfficialAskAiBridge.callback.onResult(new OfficialAskAiBridge.Result(id,VoiceIntent.parse(s.asr,"{\"action\":\"wechat_pending\"}"),null));Handler.drain();
  JSONArray ts=VoiceSemantic.status().getJSONArray("recent_timings");JSONObject last=ts.getJSONObject(ts.length()-1);
  check(last.getString("route").equals("model")&&last.getLong("classifier_ms")==125&&last.getString("intent_classifier_state").equals("complete"),"model timing comes from monotonic callback boundaries");
  check(!ts.toString().contains("PRIVATE_")&&ts.length()<=8,"natural-route timing output is bounded and content-free");
  System.out.println("PASS actual semantic fallback and ambiguity checks="+checks);
 }
 public static void main(String[] args){try{switch(args[0]){case "deadlock_baseline":deadlock(true);break;case "deadlock_fixed":deadlock(false);break;
  case "context":context();break;case "render":render();break;case "stale":stale();break;case "command":command();break;case "completion":completion();break;case "cleanup":cleanup();break;case "navigation":navigation();break;case "natural":natural();break;default:throw new AssertionError();}System.exit(0);
 }catch(Throwable failure){failure.printStackTrace();System.exit(1);}}
}
