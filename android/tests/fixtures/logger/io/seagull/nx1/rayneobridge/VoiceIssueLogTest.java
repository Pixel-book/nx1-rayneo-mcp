// Synthetic test fixture; no vendor implementation or live account data.
package io.seagull.nx1.rayneobridge;
import java.io.*;import java.nio.charset.StandardCharsets;import java.nio.file.*;import java.nio.file.attribute.*;
import java.util.*;import java.util.concurrent.*;import org.json.*;import android.content.Context;
public class VoiceIssueLogTest {
 static int checks,skipped;static final long NOW=1800000000000L;
 static void check(boolean value,String why){checks++;if(!value)throw new AssertionError(why);}
 interface Throwing{void run()throws Exception;}
 static void rejects(Throwing operation,String why)throws Exception{try{operation.run();throw new AssertionError(why);}catch(IOException|IllegalArgumentException expected){checks++;}}
 static byte[] row(int n,long at,String text)throws Exception{return VoiceIssueLog.payload(String.format("%016x",n),"query_timeout",text,"固定测试回复",new JSONObject().put("total_ms",123),at);}
 static File[] rows(File dir){File[] files=dir.listFiles(f->f.getName().endsWith(".json"));return files==null?new File[0]:files;}
 static JSONObject read(File file)throws Exception{return new JSONObject(new String(Files.readAllBytes(file.toPath()),StandardCharsets.UTF_8));}
 static void remove(Path dir)throws Exception {if(!Files.exists(dir,LinkOption.NOFOLLOW_LINKS))return;
  if(Files.isDirectory(dir,LinkOption.NOFOLLOW_LINKS))try(DirectoryStream<Path> files=Files.newDirectoryStream(dir)){for(Path file:files)remove(file);}
  Files.deleteIfExists(dir);}
 static void payload()throws Exception {
  check(!VoiceIssueLog.failure("sent")&&!VoiceIssueLog.failure("waiting_replies")&&!VoiceIssueLog.failure("LOCAL_REPLY"),"normal successful messages never selected");
  check(VoiceIssueLog.failure("query_timeout")&&VoiceIssueLog.failure("semantic_deadline"),"known errors selected");
  rejects(()->VoiceIssueLog.payload("not-a-turn","query_timeout","","",null,NOW),"invalid turn");
  rejects(()->VoiceIssueLog.payload("0123456789abcdef","normal_success","","",null,NOW),"normal phase cannot create payload");
  JSONObject one=new JSONObject(new String(row(1,NOW,"独立合成口述"),StandardCharsets.UTF_8));
  JSONObject later=new JSONObject(new String(row(1,NOW+99,"changed"),StandardCharsets.UTF_8));
  check(one.getString("event_id").equals(later.getString("event_id")),"event key stable across repeated callback time");
  check(one.getString("source").equals("voice")&&one.getString("module").equals("nx1-lsp"),"fixed scope");
  check(one.getJSONObject("versions").getString("module").equals("0.3.4"),"version marker");
  check(one.getLong("elapsed_ms")==123&&one.getJSONArray("stages").length()==1,"timing accepted");
  String[] privateTexts={"api_key=shortValue","secret=shortValue","Cookie: shortValue","password shortValue","密码 shortValue",
    "Authorization: Bearer shortValue","refresh_token=shortValue","client_secret=shortValue","token=shortValue","\"secret\":\"shortValue\"",
    "-----BEGIN PRIVATE KEY-----shortValue-----END PRIVATE KEY-----","Bearer shortValue","Basic c2hvcnRWYWx1ZQ==",
    "ghp_abcdefghijklmnopSHORTVALUE","sk-proj-abcdefghijklmnopSHORTVALUE","https://private.example/?token=shortValue"};
  for(String value:privateTexts){String scrub=VoiceIssueLog.scrub(value,1200);check(!scrub.contains("shortValue")&&!scrub.contains("SHORTVALUE")&&!scrub.contains("c2hvcn")&&!scrub.contains("private.example"),"secret omitted");}
  String emoji=new String(Character.toChars(0x1f600));String huge=String.join("",Collections.nCopies(3000,emoji));
  String bounded=VoiceIssueLog.scrub(huge,1200);check(bounded.codePointCount(0,bounded.length())==1200,"codepoint cap");
  check(VoiceIssueLog.payload("0123456789abcdef","query_timeout",huge,huge,null,NOW).length<=8192,"serialized bound");
  JSONObject badTiming=new JSONObject().put("total_ms",-1).put("executor_ms",86400001L).put("token","DO_NOT_STORE");
  JSONObject checked=new JSONObject(new String(VoiceIssueLog.payload("0123456789abcdef","query_timeout","x","y",badTiming,NOW),StandardCharsets.UTF_8));
  check(checked.getLong("elapsed_ms")==0&&checked.getJSONArray("stages").length()==0&&!checked.toString().contains("DO_NOT_STORE"),"unapproved timings omitted");
 }
 static void files(Path base)throws Exception {
  File dir=base.resolve("files").toFile();
  check(VoiceIssueLog.write(dir,row(1,NOW,"first"),NOW),"first file stored");
  check(!VoiceIssueLog.write(dir,row(1,NOW+100,"changed"),NOW+100),"same event later does not make conflicting second file");
  check(rows(dir).length==1&&read(rows(dir)[0]).getString("user_utterance").equals("first"),"first payload immutable");
  File marker=new File(dir,"disabled");Files.write(marker.toPath(),new byte[0]);
  check(!VoiceIssueLog.write(dir,row(2,NOW,"disabled"),NOW)&&rows(dir).length==1,"disable marker respected");Files.delete(marker.toPath());
  check(!VoiceIssueLog.write(dir,row(2,NOW-15L*86400000,"old"),NOW),"too old event not reinserted");
  rejects(()->VoiceIssueLog.write(dir,row(2,NOW+300001,"future"),NOW),"future timestamp rejected");
  JSONObject tamper=new JSONObject(new String(row(2,NOW,"x"),StandardCharsets.UTF_8)).put("event_id","voice-0000000000000003-query_timeout");
  rejects(()->VoiceIssueLog.write(dir,tamper.toString().getBytes(StandardCharsets.UTF_8),NOW),"event key must match turn and code");
  File expired=new File(dir,"1700000000000-voice-0000000000000010-query_timeout.json");Files.write(expired.toPath(),row(16,1700000000000L,"expired"));
  File partial=new File(dir,".issue-crash-residue.tmp");Files.write(partial.toPath(),"partial private fixture".getBytes(StandardCharsets.UTF_8));
  check(VoiceIssueLog.write(dir,row(2,NOW,"new"),NOW)&&!expired.exists(),"old file removed without full content read");
  check(!partial.exists(),"crash-left temporary file removed under exclusive writer lock");
  for(int i=3;i<=515;i++)check(VoiceIssueLog.write(dir,row(i,NOW+i,"bounded"),NOW+i),"bounded insertion");
  check(rows(dir).length==512,"exact 512 data-file maximum");
  check(Arrays.stream(rows(dir)).noneMatch(f->f.getName().contains("0000000000000001-")),"oldest evicted");
  check(Arrays.stream(Objects.requireNonNull(dir.listFiles())).noneMatch(f->f.getName().endsWith(".tmp")),"no partial temp left");
  if(Files.getFileStore(dir.toPath()).supportsFileAttributeView("posix")) {
   check(Files.getPosixFilePermissions(dir.toPath()).equals(PosixFilePermissions.fromString("rwx------")),"private directory");
   check(Files.getPosixFilePermissions(rows(dir)[0].toPath()).equals(PosixFilePermissions.fromString("rw-------")),"private data");
  }else skipped++;
  File blocked=base.resolve("not-directory").toFile();Files.write(blocked.toPath(),new byte[0]);
  rejects(()->VoiceIssueLog.write(blocked,row(999,NOW,"blocked"),NOW),"filesystem refusal never replaced");
  Path outside=base.resolve("outside");Files.createDirectories(outside);
  Path link=base.resolve("linked");
  try{Files.createSymbolicLink(link,outside);rejects(()->VoiceIssueLog.write(link.toFile(),row(998,NOW,"link"),NOW),"symlink parent rejected");
   check(Files.list(outside).count()==0,"outside directory remains untouched");Files.delete(link);
   Path linkRow=dir.toPath().resolve("1800000000999-voice-0000000000000999-query_timeout.json");
   Path victim=base.resolve("victim");Files.write(victim,"private sentinel".getBytes(StandardCharsets.UTF_8));Files.createSymbolicLink(linkRow,victim);
   rejects(()->VoiceIssueLog.write(dir,row(999,NOW+999,"link"),NOW+999),"symlink data rejected");
   check(new String(Files.readAllBytes(victim),StandardCharsets.UTF_8).equals("private sentinel"),"outside file unchanged");Files.delete(linkRow);
  }catch(UnsupportedOperationException|FileSystemException noSymlinks){skipped++;}
 }
 static void waitWriter()throws Exception {
  for(int i=0;i<1000;i++){if(VoiceIssueLog.status().getInt("queued")==0){Thread.sleep(80);if(VoiceIssueLog.status().getInt("queued")==0)return;}Thread.sleep(5);}throw new AssertionError("writer did not drain");
 }
 static void queue(Path base)throws Exception {
  Context ctx=new Context(base.resolve("async").toFile());ctx.entered=new CountDownLatch(1);ctx.release=new CountDownLatch(1);
  long start=System.nanoTime();VoiceIssueLog.record(ctx,"0123456789abcdef","query_timeout","synthetic","",null);
  check(TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-start)<100,"callback returns without filesystem wait");
  check(ctx.entered.await(2,TimeUnit.SECONDS),"writer reached deliberately blocked filesystem lookup");
  int dropped=VoiceIssueLog.status().getInt("dropped");JSONObject timing=new JSONObject().put("total_ms",9);
  VoiceIssueLog.record(ctx,"0123456789abcdee","query_timeout","snapshot","",timing);timing.put("total_ms",999);
  start=System.nanoTime();for(int i=0;i<80;i++)VoiceIssueLog.record(ctx,String.format("%016x",i+2000),"query_timeout","bounded","",null);
  check(TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-start)<500,"queue saturation cannot wait on slow I/O");
  check(VoiceIssueLog.status().getInt("queued")<=32&&VoiceIssueLog.status().getInt("dropped")>dropped,"queue bounded and drops counted");
  int beforeCalls=ctx.calls;VoiceIssueLog.record(ctx,"0123456789abcddd","waiting_replies","normal","normal",null);
  check(ctx.calls==beforeCalls,"successful answer never queries path");
  ctx.release.countDown();waitWriter();
  File dir=new File(ctx.dir,"nx1-issues-v1");File[] written=rows(dir);check(written.length<=33&&written.length>=2,"only bounded queued failures written");
  JSONObject snapshot=null;for(File file:written){JSONObject event=read(file);if(event.getString("turn_id").equals("0123456789abcdee"))snapshot=event;}
  check(snapshot!=null&&snapshot.getLong("elapsed_ms")==9,"caller timing snapshot immutable after enqueue");
  Context broken=new Context(base.resolve("broken").toFile());broken.fail=true;dropped=VoiceIssueLog.status().getInt("dropped");
  VoiceIssueLog.record(broken,"0123456789abcaaa","query_timeout","api_key=DO_NOT_LEAK","",null);
  for(int i=0;i<200&&VoiceIssueLog.status().getInt("dropped")==dropped;i++)Thread.sleep(5);
  check(VoiceIssueLog.status().getInt("dropped")==dropped+1,"worker filesystem exception is contained");
  check(!VoiceIssueLog.status().toString().contains("NEVER_PRINT")&&!VoiceIssueLog.status().toString().contains("DO_NOT_LEAK"),"status only counts");
 }
 public static void main(String[] args)throws Exception {
  Path base=Files.createTempDirectory("nx1-issue-test-");try{payload();if(Files.getFileStore(base).supportsFileAttributeView("posix")){files(base);queue(base);}else{skipped++;System.out.println("SKIP POSIX file/queue tests: run on Unix to verify permissions");}
   System.out.println("PASS actual VoiceIssueLog checks="+checks+" platform_skips="+skipped+" device_operations=0 network_calls=0");
  }finally{remove(base);}
 }
}
