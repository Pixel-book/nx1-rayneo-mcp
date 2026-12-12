package io.seagull.nx1.rayneobridge;

import android.content.Context;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.channels.FileChannel;
import java.nio.channels.FileLock;
import java.nio.ByteBuffer;
import java.nio.file.*;
import java.nio.file.attribute.PosixFilePermissions;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import org.json.*;

/** Failure-only telemetry for our module. Never calls the host, a model, or the network. */
final class VoiceIssueLog {
    private static final long RETENTION_MS=14L*86400000L;
    private static final Set<String> FAILURES=new HashSet<>(Arrays.asList(
        "semantic_failed","semantic_deadline","semantic_model_timeout","semantic_model_not_ready",
        "semantic_model_rejected","semantic_model_start_failed","semantic_model_native_error",
        "semantic_model_invalid_output","semantic_model_action_rejected","semantic_model_bridge_failure",
        "semantic_model_incomplete","query_timeout","query_incomplete","read_unavailable","unconfirmed",
        "authorization_required","account_unavailable","context_stale","session_expired","transport_error"));
    private static final ThreadPoolExecutor WRITER=new ThreadPoolExecutor(0,1,10,TimeUnit.SECONDS,
        new ArrayBlockingQueue<>(32),r->{Thread t=new Thread(r,"NX1-IssueLog");t.setDaemon(true);return t;});
    private static final AtomicInteger WRITTEN=new AtomicInteger(),DROPPED=new AtomicInteger();
    static boolean failure(String code){return FAILURES.contains(code);}
    static void record(Context context,String turn,String code,String utterance,String display,JSONObject timing) {
        if(context==null||!failure(code))return;
        try {
            if(turn==null||!turn.matches("[a-f0-9]{16}"))return;
            // Callback work stays bounded. No path lookup, regex scrubbing, JSON
            // serialization, disk access, or waiting on the writer here.
            final String rawUtterance=bounded(utterance),rawDisplay=bounded(display);
            final JSONObject snapshot=new JSONObject();
            if(timing!=null)for(String key:new String[]{"context_ms","classifier_ms","executor_ms","render_ms","total_ms"}) {
                Object value=timing.opt(key);if(value instanceof Number)snapshot.put(key,((Number)value).longValue());
            }
            final long at=System.currentTimeMillis();
            WRITER.execute(()->{try{
                byte[] bytes=payload(turn,code,rawUtterance,rawDisplay,snapshot,at);
                File parent=new File(context.getFilesDir(),"nx1-issues-v1");
                if(write(parent,bytes,System.currentTimeMillis()))WRITTEN.incrementAndGet();
            }catch(Throwable ignored){DROPPED.incrementAndGet();}});
        } catch(Throwable ignored){DROPPED.incrementAndGet();}
    }
    private static String bounded(String value){return value==null?"":value.substring(0,Math.min(value.length(),8192));}
    static String scrub(String value,int limit) {
        if(value==null)return "";
        value=bounded(value);
        if(value.matches("(?is).*(?:验证码|密码|密钥|口令|authorization|password|passwd|(?:refresh|access|id)[_ -]?token|api[_ -]?key|client[_ -]?secret|cookie|\\b(?:token|secret)\\b|PRIVATE KEY).*"))return "[sensitive text omitted]";
        value=value.replaceAll("(?i)Bearer\\s+[^\\s,;]+|(?:sk|pk)-(?:proj-)?[A-Za-z0-9_-]{12,}|eyJ[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}","[redacted]");
        value=value.replaceAll("(?i)\\bBasic\\s+[A-Za-z0-9+/=]+|\\bgh[pousr]_[A-Za-z0-9_]{15,}|\\bgithub_pat_[A-Za-z0-9_]{15,}","[redacted]")
                   .replaceAll("(?i)(?:https?|wss?|ftp)://[^\\s<>\\\"]+","[url omitted]")
                   .replaceAll("[A-Za-z0-9_+/=-]{40,}","[long value omitted]")
                   .replaceAll("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f]","");
        return value.codePointCount(0,value.length())>limit?value.substring(0,value.offsetByCodePoints(0,limit)):value;
    }
    static byte[] payload(String turn,String code,String utterance,String display,JSONObject timing,long at)throws Exception {
        if(turn==null||!turn.matches("[a-f0-9]{16}")||!failure(code)||at<0)throw new IllegalArgumentException();
        JSONObject out=new JSONObject().put("event_id","voice-"+turn+"-"+code).put("turn_id",turn)
            .put("source","voice").put("error_code",code).put("phase",code).put("module","nx1-lsp")
            .put("versions",new JSONObject().put("module","0.3.4")).put("occurred_at_ms",at)
            .put("metadata",new JSONObject().put("time_basis","device_wall"))
            .put("user_utterance",scrub(utterance,1200)).put("assistant_display",scrub(display,160));
        JSONArray stages=new JSONArray();long elapsed=0;
        if(timing!=null)for(String key:new String[]{"context_ms","classifier_ms","executor_ms","render_ms","total_ms"}) {
            Object raw=timing.opt(key);
            if(raw instanceof Number) {
                long n=((Number)raw).longValue();if(n>=0&&n<=86400000L) {
                    stages.put(new JSONObject().put("name",key).put("elapsed_ms",n));
                    if("total_ms".equals(key))elapsed=n;
                }
            }
        }
        out.put("elapsed_ms",elapsed).put("stages",stages);
        byte[] data=out.toString().getBytes(StandardCharsets.UTF_8);
        if(data.length>8192)throw new IllegalArgumentException();return data;
    }
    private static void privateMode(Path path,boolean directory)throws Exception {
        if(Files.getFileStore(path).supportsFileAttributeView("posix")) {
            Files.setPosixFilePermissions(path,PosixFilePermissions.fromString(directory?"rwx------":"rw-------"));return;
        }
        File file=path.toFile();
        if(!file.setReadable(false,false)||!file.setWritable(false,false)||!file.setExecutable(false,false)
            ||!file.setReadable(true,true)||!file.setWritable(true,true)||(directory&&!file.setExecutable(true,true)))throw new IOException();
    }
    static boolean write(File parent,byte[] data,long now)throws Exception {
        if(data==null||data.length>8192||now<0||!parent.getCanonicalFile().equals(parent.getAbsoluteFile()))throw new IOException();
        Path dir=parent.toPath();
        if(!Files.exists(dir,LinkOption.NOFOLLOW_LINKS))Files.createDirectories(dir);
        if(!Files.isDirectory(dir,LinkOption.NOFOLLOW_LINKS))throw new IOException();
        privateMode(dir,true);
        if(Files.exists(dir.resolve("disabled"),LinkOption.NOFOLLOW_LINKS))return false;
        Path lockPath=dir.resolve(".writer.lock");
        if(Files.exists(lockPath,LinkOption.NOFOLLOW_LINKS)&&!Files.isRegularFile(lockPath,LinkOption.NOFOLLOW_LINKS))throw new IOException();
        try(FileChannel channel=FileChannel.open(lockPath,StandardOpenOption.CREATE,StandardOpenOption.WRITE,LinkOption.NOFOLLOW_LINKS)) {
            privateMode(lockPath,false);
            try(FileLock lock=channel.tryLock()) {if(lock==null)return false;return writeLocked(parent,data,now);}
        }
    }
    private static boolean writeLocked(File parent,byte[] data,long now)throws Exception {
        JSONObject row=new JSONObject(new String(data,StandardCharsets.UTF_8));
        String id=row.getString("event_id");long at=row.getLong("occurred_at_ms");
        String code=row.getString("error_code"),turn=row.getString("turn_id");
        if(!turn.matches("[a-f0-9]{16}")||!id.equals("voice-"+turn+"-"+code)||!failure(code)
            ||at<1000000000000L||at>9999999999999L||at>now+300000L)throw new IOException();
        if(at<now-RETENTION_MS)return false;
        // A killed process can leave a partial temporary file. The exclusive
        // writer lock means no live writer owns these files now.
        File[] partials=parent.listFiles(f->f.getName().matches("\\.issue-[A-Za-z0-9_-]+\\.tmp"));
        if(partials==null)throw new IOException();
        for(File partial:partials) {
            if(!Files.isRegularFile(partial.toPath(),LinkOption.NOFOLLOW_LINKS))throw new IOException();
            Files.delete(partial.toPath());
        }
        File[] old=parent.listFiles(f->f.getName().matches("[0-9]{13}-voice-[a-f0-9]{16}-[a-z_]{1,64}\\.json"));
        if(old==null)throw new IOException();Arrays.sort(old,Comparator.comparing(File::getName));
        int remaining=old.length;
        boolean duplicate=false;
        for(File file:old) {
            if(!Files.isRegularFile(file.toPath(),LinkOption.NOFOLLOW_LINKS)||!file.getCanonicalFile().equals(file.getAbsoluteFile()))throw new IOException();
            if(file.getName().endsWith("-"+id+".json"))duplicate=true;
        }
        for(File file:old) {
            long time=Long.parseLong(file.getName().substring(0,13));
            if(time<now-RETENTION_MS||(!duplicate&&remaining>=512)){Files.delete(file.toPath());remaining--;}
        }
        if(duplicate)return false;
        if(remaining>=512)throw new IOException();
        File target=new File(parent,String.format(Locale.ROOT,"%013d",at)+"-"+id+".json");
        if(Files.exists(target.toPath(),LinkOption.NOFOLLOW_LINKS))return false;
        File temp=File.createTempFile(".issue-",".tmp",parent);
        try {
            privateMode(temp.toPath(),false);
            try(FileChannel out=FileChannel.open(temp.toPath(),StandardOpenOption.WRITE,LinkOption.NOFOLLOW_LINKS)) {
                ByteBuffer buffer=ByteBuffer.wrap(data);while(buffer.hasRemaining())out.write(buffer);out.force(true);
            }
            Files.move(temp.toPath(),target.toPath(),StandardCopyOption.ATOMIC_MOVE);return true;
        } finally {Files.deleteIfExists(temp.toPath());}
    }
    static JSONObject status() {
        JSONObject out=new JSONObject();try{out.put("written",WRITTEN.get()).put("dropped",DROPPED.get())
            .put("queued",WRITER.getQueue().size()).put("retention_days",14).put("failure_only",true);
        }catch(Exception ignored){}return out;
    }
}
