package io.seagull.nx1.display;

import android.app.Activity;
import android.content.*;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.*;
import java.util.concurrent.*;
import javax.crypto.*;
import javax.crypto.spec.GCMParameterSpec;

/** User-initiated native consent. Read and voice grants belong to separate local clients. */
final class WechatInbox {
    interface Callback { void done(Result result); }
    static final class Result {
        final String accountScope, error;
        final List<ReplyInbox.Message> messages;
        final boolean complete;
        Result(String accountScope, List<ReplyInbox.Message> messages, boolean complete, String error) {
            this.accountScope=accountScope; this.messages=messages; this.complete=complete; this.error=error;
        }
    }
    private static final class ScopeState {
        final Object lock = new Object(), calls = new Object();
        final ExecutorService work = Executors.newSingleThreadExecutor();
        long generation, authorizing = -1;
        boolean revoking;
        ServerSocket active;
        String protocolGrant="",protocol;
        long protocolUntil;
    }
    private static final ScopeState READ_STATE = new ScopeState(), VOICE_STATE = new ScopeState();
    private final boolean voice;
    private final String keyName;
    private final ScopeState state;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final SharedPreferences prefs;
    WechatInbox(Context ctx) { this(ctx,false); }
    private WechatInbox(Context ctx, boolean voice) {
        this.voice = voice;
        keyName = voice ? "nx1.wechat.voice.send.v1" : "nx1.wechat.inbox.read.v1";
        state = voice ? VOICE_STATE : READ_STATE;
        prefs = ctx.getApplicationContext().getSharedPreferences(keyName,Context.MODE_PRIVATE);
    }
    static WechatInbox voice(Context ctx) { return new WechatInbox(ctx,true); }
    boolean isAuthorized() { synchronized (state.lock) { return !state.revoking && prefs.contains("grant"); } }
    private static Result empty(String error) { return new Result("",Collections.emptyList(),false,error); }
    static String failureMessage(Exception ex) {
        if(ex instanceof WechatWire.Problem) {
            WechatWire.Problem problem=(WechatWire.Problem)ex;
            if(problem.invalidGrant)return "微信授权已失效，请重新连接。";
            if(problem.tokenEndpoint)return "微信授权服务暂时无法完成验证，请稍后重试。";
            if(problem.status==403)return "此操作未获授权。";
            if(problem.status==401)return "微信服务暂时无法验证身份，请重新检查连接。";
            return "微信服务暂时无法完成请求。";
        }
        if(ex instanceof SocketTimeoutException)return "等待超时，请稍后重试。";
        if(ex instanceof GrantUnavailable)return "无法读取本机微信授权，请解锁后重试。";
        return "无法完成微信请求，请检查网络和微信小号的在线状态。";
    }
    private interface Job { Result run(long rev) throws Exception; }
    private void run(Callback cb, Job job) {
        final long rev;
        synchronized (state.lock) { rev = state.generation; }
        state.work.execute(() -> {
            Result value;
            try { check(rev); value = job.run(rev); }
            catch (Exception ex) { value = empty(failureMessage(ex)); }
            final Result result = value;
            main.post(() -> {
                boolean current; synchronized (state.lock) { current = state.generation == rev; }
                cb.done(current ? result : empty("已取消本次微信操作。"));
            });
        });
    }
    private void check(long rev) throws IOException {
        synchronized (state.lock) { if (rev != state.generation) throw new IOException("cancelled"); }
    }
    private SecretKey key() throws Exception {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        if (store.containsAlias(keyName)) return (SecretKey)store.getKey(keyName,null);
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,"AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(keyName,KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return generator.generateKey();
    }
    private void save(JSONObject grant, long rev) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE,key());
        byte[] bytes = cipher.doFinal(grant.toString().getBytes(StandardCharsets.UTF_8));
        String out = Base64.getEncoder().encodeToString(cipher.getIV()) + "." + Base64.getEncoder().encodeToString(bytes);
        synchronized (state.lock) {
            check(rev);
            if (!prefs.edit().putString("grant",out).commit()) throw new IOException("store");
        }
    }
    private static final class GrantUnavailable extends IOException { }
    private JSONObject grant() throws GrantUnavailable {
        try {
            String encoded = prefs.getString("grant","");
            String[] fields = encoded.split("\\.",-1);
            if (fields.length != 2) throw new GrantUnavailable();
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE,key(),new GCMParameterSpec(128,Base64.getDecoder().decode(fields[0])));
            return new JSONObject(new String(cipher.doFinal(Base64.getDecoder().decode(fields[1])),StandardCharsets.UTF_8));
        } catch(Exception unavailable) { throw new GrantUnavailable(); }
    }
    void authorize(Activity activity, Callback cb) {
        final long owner;
        synchronized (state.lock) {
            if (state.revoking || state.authorizing == state.generation || isAuthorized()) {
                main.post(() -> cb.done(empty(isAuthorized() ? null : state.revoking ? "正在撤销微信授权。" : "浏览器授权已打开。")));
                return;
            }
            owner = state.generation;
            state.authorizing = owner;
        }
        run(cb,rev -> {
            try (ServerSocket server = new ServerSocket()) {
                server.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"),0),4);
                synchronized (state.lock) { check(rev); state.active=server; }
                String client = prefs.getString("client","");
                if (client.isEmpty()) {
                    client = WechatWire.register(WechatWire.HTTPS,voice);
                    if (!prefs.edit().putString("client",client).commit()) throw new IOException("client");
                }
                String redirect = "http://127.0.0.1:" + server.getLocalPort() + (voice ? WechatWire.VOICE_PATH : WechatWire.PATH);
                String state = WechatWire.random(), verifier = WechatWire.random();
                String url = WechatWire.authorizeUrl(client,redirect,state,verifier,voice);
                FutureTask<Boolean> launch = new FutureTask<>(() -> {
                    check(rev);
                    if (activity.isFinishing() || activity.isDestroyed()) return false;
                    activity.startActivity(new Intent(Intent.ACTION_VIEW,Uri.parse(url)).addCategory(Intent.CATEGORY_BROWSABLE));
                    return true;
                });
                main.post(launch);
                if (!launch.get(8,TimeUnit.SECONDS)) throw new IOException("browser unavailable");
                String code = awaitCode(server,state,voice);
                check(rev);
                JSONObject issued = WechatWire.token(WechatWire.HTTPS,client,voice,"grant_type","authorization_code",
                        "code",code,"code_verifier",verifier,"redirect_uri",redirect);
                try { save(issued,rev); }
                catch (Exception failure) {
                    WechatWire.revoke(WechatWire.HTTPS,client,issued.getString("r"));
                    throw failure;
                }
                return empty(null);
            } finally { synchronized (state.lock) { state.active=null; if (state.authorizing == owner) state.authorizing=-1; } }
        });
    }
    static String awaitCode(ServerSocket server, String state) throws Exception {
        return awaitCode(server,state,false);
    }
    static String awaitCode(ServerSocket server, String state, boolean voice) throws Exception {
        long end = System.nanoTime()+TimeUnit.MINUTES.toNanos(5);
        while (System.nanoTime() < end) {
            server.setSoTimeout((int)Math.max(1,TimeUnit.NANOSECONDS.toMillis(end-System.nanoTime())));
            try (Socket s=server.accept()) {
                if (!s.getInetAddress().isLoopbackAddress()) continue;
                s.setSoTimeout(1500);
                try {
                    long requestEnd=Math.min(end,System.nanoTime()+TimeUnit.SECONDS.toNanos(4));
                    InputStream in = new BufferedInputStream(s.getInputStream());
                    String[] first = line(in,4096,requestEnd).split(" ",-1);
                    String host = "";
                    int total=0;
                    while (true) {
                        String line=line(in,2048,requestEnd);
                        if (line.isEmpty()) break;
                        total += line.length();
                        if (total>8192) throw new IOException("headers");
                        int colon=line.indexOf(':');
                        if (colon<1) throw new IOException("header");
                        if ("host".equalsIgnoreCase(line.substring(0,colon))) {
                            if (!host.isEmpty()) throw new IOException("duplicate host");
                            host=line.substring(colon+1).trim();
                        }
                    }
                    String code=null;
                    if (first.length==3 && "GET".equals(first[0]) && "HTTP/1.1".equals(first[2])
                            && ("127.0.0.1:"+server.getLocalPort()).equals(host)) code=WechatWire.callback(first[1],state,voice);
                    String response=code == null ? "400 Bad Request" : "200 OK";
                    String body=code == null ? "Invalid callback." : "You can return to the NX1 app.";
                    s.getOutputStream().write(("HTTP/1.1 "+response+"\r\nContent-Type: text/plain; charset=utf-8\r\n"
                            +"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\nContent-Length: "
                            +body.length()+"\r\n\r\n"+body).getBytes(StandardCharsets.US_ASCII));
                    if (code!=null) return code;
                } catch (WechatWire.Problem denied) { throw denied; }
                catch (IOException | IllegalArgumentException | URISyntaxException malformed) { /* Ignore invalid local calls. */ }
            }
        }
        throw new SocketTimeoutException();
    }
    private static String line(InputStream in,int max,long deadline) throws IOException {
        ByteArrayOutputStream out=new ByteArrayOutputStream();
        while (out.size()<max) {
            if (System.nanoTime() >= deadline) throw new SocketTimeoutException();
            int b=in.read();
            if (b<0) throw new EOFException();
            if (b=='\n') {
                byte[] data=out.toByteArray();
                if (data.length==0 || data[data.length-1]!='\r') throw new IOException("line");
                return new String(data,0,data.length-1,StandardCharsets.US_ASCII);
            }
            out.write(b);
        }
        throw new IOException("line limit");
    }
    void load(Callback cb) {
        run(cb,rev -> {
            if (!isAuthorized()) return empty("请先连接微信。");
            JSONObject saved = grant();
            boolean refreshed=saved.getLong("e") < System.currentTimeMillis()+60000;
            if (refreshed) saved=refresh(saved,rev);
            try { return read(saved,rev); }
            catch (WechatWire.Problem ex) {
                if (ex.status!=401 || refreshed) throw ex;
                return read(refresh(saved,rev),rev);
            }
        });
    }
    private JSONObject refresh(JSONObject previous,long rev) throws Exception {
        return refresh(previous,rev,WechatWire.HTTPS);
    }
    private JSONObject refresh(JSONObject previous,long rev,WechatWire.Post transport) throws Exception {
        check(rev);
        String client=prefs.getString("client","");
        JSONObject next;
        try { next=WechatWire.token(transport,client,voice,"grant_type","refresh_token","refresh_token",previous.getString("r")); }
        catch (WechatWire.Problem ex) {
            if (ex.invalidGrant) {
                synchronized (state.lock) { check(rev); if (!prefs.edit().remove("grant").commit()) throw new IOException("store"); }
                throw new WechatWire.Problem(401,true,true);
            }
            throw ex;
        }
        try { save(next,rev); }
        catch (Exception failure) {
            WechatWire.revoke(transport,client,next.getString("r"));
            throw failure;
        }
        return next;
    }
    private Result read(JSONObject saved, long rev) throws Exception {
        check(rev);
        WechatWire.Mcp api=new WechatWire.Mcp(WechatWire.HTTPS,saved.getString("a"));
        WechatProjection.Snapshot snapshot=new WechatProjection((name,args) -> {
            check(rev); return api.tool(name,args);
        }).load();
        return new Result(snapshot.account,snapshot.rows,snapshot.complete,null);
    }
    interface VoiceOperation<T> { T run(WechatWire.Read api) throws Exception; }
    <T> T withVoiceTools(VoiceOperation<T> operation) throws Exception {
        return withVoiceTools(operation,25000);
    }
    <T> T withVoiceTools(VoiceOperation<T> operation, long timeoutMs) throws Exception {
        if (!voice || Looper.myLooper() == Looper.getMainLooper()) throw new IOException("voice_background_required");
        if (timeoutMs < 1000 || timeoutMs > 45000) throw new IOException("voice_timeout_invalid");
        final long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs);
        final ThreadLocal<Long> callDeadline = new ThreadLocal<>();
        final WechatWire.Post transport = (url,media,payload,bearer,version) -> {
            Long limit=callDeadline.get();
            return WechatWire.httpsUntil(limit==null?deadline:Math.min(deadline,limit))
                    .call(url,media,payload,bearer,version);
        };
        // One local grant refresh at a time. Revocation uses the separate short state lock.
        long lockStarted=WechatReadDiagnostics.now();
        synchronized (state.calls) {
            WechatReadDiagnostics.stage("lock_wait",lockStarted,null);
            WechatWire.budget(deadline,1000);
            final long rev;
            synchronized (state.lock) {
                if (state.revoking || !prefs.contains("grant")) throw new IOException("voice_authorization_required");
                rev = state.generation;
            }
            long grantStarted=WechatReadDiagnostics.now();
            JSONObject saved;
            try {saved=grant();WechatReadDiagnostics.stage("grant",grantStarted,null);}
            catch(Exception error){WechatReadDiagnostics.stage("grant",grantStarted,error);throw error;}
            if (!WechatWire.VOICE_SCOPE.equals(saved.optString("s"))) throw new IOException("voice_scope_required");
            boolean refreshed = saved.getLong("e") < System.currentTimeMillis() + 60000;
            if (refreshed) {
                long started=WechatReadDiagnostics.now();
                try{saved=refresh(saved,rev,transport);WechatReadDiagnostics.stage("refresh",started,null);}
                catch(Exception error){WechatReadDiagnostics.stage("refresh",started,error);throw error;}
            }
            check(rev);
            WechatWire.Mcp connected;
            String fingerprint=WechatWire.hash(saved.getString("a"));
            boolean reuse=state.protocol!=null && fingerprint.equals(state.protocolGrant) && WechatReadDiagnostics.now()<state.protocolUntil;
            long initializedAt=WechatReadDiagnostics.now();
            try { connected = new WechatWire.Mcp(transport,saved.getString("a"),true,reuse?state.protocol:null); }
            catch (WechatWire.Problem e) {
                // Only initialization is retried: it cannot have sent a message.
                if (e.status != 401 || refreshed) {WechatReadDiagnostics.stage("mcp_init",initializedAt,e);throw e;}
                saved=refresh(saved,rev,transport);
                fingerprint=WechatWire.hash(saved.getString("a"));
                connected = new WechatWire.Mcp(transport,saved.getString("a"),true);
            } catch(Exception error){WechatReadDiagnostics.stage("mcp_init",initializedAt,error);throw error;}
            if(!reuse) {
                state.protocolGrant=fingerprint;state.protocol=connected.protocolVersion();
                state.protocolUntil=WechatReadDiagnostics.now()+600000;
            }
            WechatReadDiagnostics.stage(reuse?"mcp_reuse":"mcp_init",initializedAt,null);
            final WechatWire.Mcp api = connected;
            T value = operation.run(new WechatWire.Read() {
                public boolean supportsInboxPage(){return true;}
                public boolean supportsContactCandidates(){return true;}
                public long remainingMillis() {
                    return Math.max(0,TimeUnit.NANOSECONDS.toMillis(deadline-System.nanoTime()));
                }
                public JSONObject tool(String name,JSONObject args)throws Exception {
                    return tool(name,args,remainingMillis());
                }
                public JSONObject tool(String name,JSONObject args,long maxMillis)throws Exception {
                    if(maxMillis<=0)throw new SocketTimeoutException("voice_deadline");
                    check(rev);
                    WechatWire.budget(deadline,1000);
                    long limit=System.nanoTime()+TimeUnit.MILLISECONDS.toNanos(Math.min(45000,maxMillis));
                    callDeadline.set(Math.min(deadline,limit));
                    long started=WechatReadDiagnostics.now();Throwable failure=null;
                    try {
                        JSONObject reply=api.tool(name,args);
                        check(rev);
                        return reply;
                    } catch(Exception error){
                        failure=error;
                        if(error instanceof WechatWire.Problem && ((WechatWire.Problem)error).status==401)state.protocol=null;
                        throw error;
                    }
                    finally {WechatReadDiagnostics.stage(name,started,failure);callDeadline.remove();}
                }
            });
            check(rev);
            WechatWire.budget(deadline,1000);
            return value;
        }
    }
    void revoke(Callback cb) {
        synchronized (state.lock) {
            if (state.revoking) {
                main.post(() -> cb.done(empty("正在撤销微信授权。")));
                return;
            }
            state.generation++;
            state.revoking = true;
            if (state.active!=null) try { state.active.close(); } catch(IOException ignored) { }
        }
        run(cb,rev -> {
            try {
                if (!prefs.contains("grant")) return empty(null);
                String client=prefs.getString("client","");
                JSONObject saved;
                try { saved=grant(); }
                finally { if (!prefs.edit().remove("grant").commit()) throw new IOException("store"); }
                try { WechatWire.revoke(WechatWire.HTTPS,client,saved.getString("r")); }
                catch (Exception ex) { return empty("已清除本机授权。服务端撤销未确认，可在 StickOS 管理页撤销。"); }
                return empty(null);
            } finally { synchronized (state.lock) { state.revoking = false; } }
        });
    }
}
