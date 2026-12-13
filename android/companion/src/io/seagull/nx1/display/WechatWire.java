package io.seagull.nx1.display;

import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.*;

/** Fixed-origin OAuth public client and stateless Streamable HTTP client. */
final class WechatWire {
    static final String ORIGIN = io.seagull.nx1.config.PublicConfig.WECHAT_ORIGIN;
    static final String RESOURCE = ORIGIN + "/wechat/mcp", ISSUER = ORIGIN + "/oauth/wechat";
    static final String SCOPE = "wechat:read offline_access", PATH = "/nx1-wechat-oauth";
    static final String VOICE_SCOPE = SCOPE, VOICE_PATH = "/nx1-wechat-voice-oauth";
    private static final String LEGACY_VOICE_SCOPE = "wechat:read wechat:send offline_access";
    static final String REGISTERED = "http://127.0.0.1" + PATH;
    static final String PROTOCOL = "2025-06-18";
    static final Set<String> READ = Collections.unmodifiableSet(new HashSet<>(Arrays.asList("wechat_get_connection_status",
            "wechat_get_listening_rules", "wechat_list_chats", "wechat_get_messages")));
    static final Set<String> VOICE = Collections.unmodifiableSet(new HashSet<>(Arrays.asList("wechat_get_connection_status",
            "wechat_list_chats", "wechat_get_messages", "wechat_get_voice_inbox_page", "wechat_get_voice_contact_candidates", "wechat_search_contacts",
            "wechat_get_send_status")));
    static final class Problem extends IOException {
        final int status;
        final boolean tokenEndpoint, invalidGrant;
        Problem(int status) { this(status,false,false); }
        Problem(int status,boolean tokenEndpoint,boolean invalidGrant) {
            super("request unsuccessful"); this.status=status; this.tokenEndpoint=tokenEndpoint;
            this.invalidGrant=tokenEndpoint && (status==400 || status==401) && invalidGrant;
        }
    }
    interface Post {
        JSONObject call(String url, String media, String payload, String bearer, String version) throws Exception;
    }
    static final Post HTTPS = (url, media, payload, bearer, version) -> post(url,media,payload,bearer,version,0);
    static Post httpsUntil(long deadlineNanos) {
        return (url,media,payload,bearer,version) -> post(url,media,payload,bearer,version,deadlineNanos);
    }
    static int budget(long deadlineNanos, int cap) throws IOException {
        if (Thread.currentThread().isInterrupted()) throw new InterruptedIOException("cancelled");
        if (deadlineNanos == 0) return cap;
        long remaining = deadlineNanos - System.nanoTime();
        if (remaining <= 0) throw new SocketTimeoutException("voice_deadline");
        return (int)Math.min(cap,Math.max(1,java.util.concurrent.TimeUnit.NANOSECONDS.toMillis(remaining)));
    }
    private static JSONObject post(String url,String media,String payload,String bearer,String version,long deadline) throws Exception {
        if (!url.equals(RESOURCE) && !url.equals(ISSUER + "/register") && !url.equals(ISSUER + "/token")
                && !url.equals(ISSUER + "/revoke")) throw new IOException("destination");
        // Enforce at the final network boundary too, including callers bypassing Mcp.tool().
        if (url.equals(RESOURCE)) requireReadOnlyRpc(payload);
        int connectWait = budget(deadline,6000);
        HttpURLConnection conn = (HttpURLConnection) new URL(url).openConnection();
        try {
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(connectWait);
            conn.setReadTimeout(budget(deadline,10000));
            conn.setUseCaches(false);
            conn.setRequestMethod("POST");
            conn.setRequestProperty("User-Agent", "NX1-Wechat-Read/1");
            conn.setRequestProperty("Accept", url.equals(RESOURCE) ? "application/json, text/event-stream" : "application/json");
            conn.setRequestProperty("Content-Type", media);
            if (bearer != null) {
                if (!url.equals(RESOURCE) || !headerToken(bearer)) throw new IOException("token");
                conn.setRequestProperty("Authorization", "Bearer " + bearer);
            }
            if (version != null) conn.setRequestProperty("MCP-Protocol-Version", version);
            byte[] data = payload.getBytes(StandardCharsets.UTF_8);
            conn.setDoOutput(true);
            conn.setFixedLengthStreamingMode(data.length);
            try (OutputStream out = conn.getOutputStream()) { budget(deadline,1000); out.write(data); }
            conn.setReadTimeout(budget(deadline,10000));
            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                boolean token=url.equals(ISSUER + "/token");
                throw new Problem(code,token,token && (code==400 || code==401) && invalidGrant(conn,deadline));
            }
            // StickOS returns Express sendStatus(200) (plain "OK") on revocation.
            if (url.equals(ISSUER + "/revoke")) return new JSONObject();
            try (InputStream in = conn.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
                byte[] buf = new byte[8192];
                int n;
                while (true) {
                    conn.setReadTimeout(budget(deadline,10000));
                    n = in.read(buf);
                    if (n == -1) break;
                    if (out.size() + n > 1024 * 1024) throw new IOException("response limit");
                    out.write(buf, 0, n);
                }
                if (out.size() == 0) return new JSONObject();
                String type = conn.getContentType();
                if (type == null || !type.split(";",2)[0].trim().equalsIgnoreCase("application/json"))
                    throw new IOException("response type");
                return new JSONObject(new String(out.toByteArray(), StandardCharsets.UTF_8));
            }
        } finally { conn.disconnect(); }
    }
    static void requireReadOnlyRpc(String payload) throws Exception {
        if (payload == null || payload.length() > 1024 * 1024) throw new IOException("invalid_rpc");
        org.json.JSONTokener reader = new org.json.JSONTokener(payload);
        Object parsed = reader.nextValue();
        if (!(parsed instanceof JSONObject) || reader.nextClean() != 0) throw new IOException("invalid_rpc");
        JSONObject rpc = (JSONObject)parsed;
        if (!"2.0".equals(rpc.opt("jsonrpc"))) throw new IOException("invalid_rpc");
        String method = rpc.optString("method", "");
        if ("initialize".equals(method) || "notifications/initialized".equals(method)) return;
        JSONObject params = rpc.optJSONObject("params");
        if (!"tools/call".equals(method) || params == null || !(params.opt("name") instanceof String)
                || !(READ.contains(params.getString("name")) || VOICE.contains(params.getString("name"))))
            throw new IOException("tool_not_allowed");
    }
    static boolean acceptsVoiceScope(String scope) {
        return VOICE_SCOPE.equals(scope) || LEGACY_VOICE_SCOPE.equals(scope);
    }
    // A proxy error, invalid_client or timeout must not erase a locally saved refresh grant.
    private static boolean invalidGrant(HttpURLConnection conn,long deadline) {
        try (InputStream in=conn.getErrorStream()) {
            String type=conn.getContentType();
            if(in==null || type==null || !"application/json".equalsIgnoreCase(type.split(";",2)[0].trim()))return false;
            byte[] data=new byte[4097];
            int length=0;
            while(length<data.length) {
                conn.setReadTimeout(budget(deadline,2000));
                int count=in.read(data,length,data.length-length);
                if(count<0)break;
                if(count==0)return false;
                length+=count;
            }
            if(length==data.length)return false;
            org.json.JSONTokener reader=new org.json.JSONTokener(new String(data,0,length,StandardCharsets.UTF_8));
            Object parsed=reader.nextValue();
            return parsed instanceof JSONObject && reader.nextClean()==0 && "invalid_grant".equals(((JSONObject)parsed).opt("error"));
        } catch(Exception ignored) { return false; }
    }
    static boolean headerToken(String t) { return t != null && t.length() <= 8192 && t.matches("[A-Za-z0-9._~+/=\\-]+"); }
    static JSONObject obj(Object... kv) throws Exception {
        JSONObject out = new JSONObject();
        for (int i = 0; i < kv.length; i += 2) out.put((String)kv[i], kv[i+1]);
        return out;
    }
    static String encode(String value) throws Exception { return URLEncoder.encode(value, "UTF-8"); }
    static String form(String... kv) throws Exception {
        StringBuilder out = new StringBuilder();
        for (int i = 0; i < kv.length; i += 2) {
            if (i != 0) out.append('&');
            out.append(encode(kv[i])).append('=').append(encode(kv[i+1]));
        }
        return out.toString();
    }
    static String random() {
        byte[] data = new byte[32];
        new SecureRandom().nextBytes(data);
        return Base64.getUrlEncoder().withoutPadding().encodeToString(data);
    }
    static String hash(String value) throws Exception {
        return Base64.getUrlEncoder().withoutPadding().encodeToString(MessageDigest.getInstance("SHA-256")
                .digest(value.getBytes(StandardCharsets.UTF_8)));
    }
    static String register(Post post) throws Exception {
        return register(post, false);
    }
    static String register(Post post, boolean voice) throws Exception {
        JSONObject body = obj("client_name", voice ? "蓝狐 NX1 · 眼镜语音微信（只读）" : "蓝狐 NX1 · 微信待回复（只读）",
                "redirect_uris", new JSONArray().put("http://127.0.0.1" + (voice ? VOICE_PATH : PATH)), "token_endpoint_auth_method", "none",
                "grant_types", new JSONArray().put("authorization_code").put("refresh_token"),
                "response_types", new JSONArray().put("code"));
        JSONObject r = post.call(ISSUER + "/register", "application/json", body.toString(), null, null);
        if (!"none".equals(r.getString("token_endpoint_auth_method")) || !headerToken(r.getString("client_id")))
            throw new IOException("registration");
        return r.getString("client_id");
    }
    static String authorizeUrl(String client, String redirect, String state, String verifier) throws Exception {
        return authorizeUrl(client,redirect,state,verifier,false);
    }
    static String authorizeUrl(String client, String redirect, String state, String verifier, boolean voice) throws Exception {
        return ISSUER + "/authorize?" + form("client_id", client, "redirect_uri", redirect, "response_type", "code",
                "resource", RESOURCE, "scope", voice ? VOICE_SCOPE : SCOPE, "state", state, "code_challenge", hash(verifier),
                "code_challenge_method", "S256");
    }
    static String callback(String target, String state) throws Exception {
        return callback(target,state,false);
    }
    static String callback(String target, String state, boolean voice) throws Exception {
        URI uri = new URI(target);
        if (uri.isAbsolute() || uri.getRawAuthority() != null || uri.getRawFragment() != null
                || !(voice ? VOICE_PATH : PATH).equals(uri.getRawPath()) || uri.getRawQuery() == null) return null;
        Map<String,String> params = new HashMap<>();
        for (String part : uri.getRawQuery().split("&")) {
            String[] pair = part.split("=", 2);
            if (pair.length != 2) return null;
            String key = URLDecoder.decode(pair[0], "UTF-8");
            if (params.put(key, URLDecoder.decode(pair[1], "UTF-8")) != null) return null;
        }
        if (!ISSUER.equals(params.get("iss")) || !MessageDigest.isEqual(state.getBytes(StandardCharsets.US_ASCII),
                params.getOrDefault("state", "").getBytes(StandardCharsets.UTF_8))) return null;
        if (params.containsKey("error")) throw new Problem(403);
        return headerToken(params.get("code")) ? params.get("code") : null;
    }
    static JSONObject token(Post post, String client, String... grant) throws Exception {
        return token(post,client,false,grant);
    }
    static JSONObject token(Post post, String client, boolean voice, String... grant) throws Exception {
        List<String> params = new ArrayList<>(Arrays.asList("client_id", client, "resource", RESOURCE));
        Collections.addAll(params, grant);
        JSONObject r = post.call(ISSUER + "/token", "application/x-www-form-urlencoded", form(params.toArray(new String[0])), null, null);
        Set<String> scopes = new HashSet<>(Arrays.asList(r.getString("scope").trim().split("\\s+")));
        String expected = voice ? VOICE_SCOPE : SCOPE;
        // Existing grants may include send, but no write tool is available in this build.
        if (voice && scopes.equals(new HashSet<>(Arrays.asList(LEGACY_VOICE_SCOPE.split(" "))))) expected = LEGACY_VOICE_SCOPE;
        if (!scopes.equals(new HashSet<>(Arrays.asList(expected.split(" "))))
                || !"Bearer".equalsIgnoreCase(r.getString("token_type")) || !headerToken(r.getString("access_token"))
                || !headerToken(r.getString("refresh_token"))) throw new IOException("scope or token");
        long ttl = r.getLong("expires_in");
        if (ttl < 1 || ttl > 31536000) throw new IOException("expiry");
        return obj("a",r.getString("access_token"),"r",r.getString("refresh_token"),"e",System.currentTimeMillis() + ttl * 1000,"s",expected);
    }
    static void revoke(Post post, String client, String refresh) throws Exception {
        post.call(ISSUER + "/revoke", "application/x-www-form-urlencoded", form("client_id",client,
                "token",refresh,"token_type_hint","refresh_token"), null, null);
    }
    interface Read {
        JSONObject tool(String name, JSONObject args) throws Exception;
        default boolean supportsInboxPage(){return false;}
        default boolean supportsContactCandidates(){return false;}
        // Older callers keep their existing behavior; the voice transport supplies an absolute budget.
        default long remainingMillis() { return Long.MAX_VALUE; }
        default JSONObject tool(String name, JSONObject args, long maxMillis) throws Exception {
            return tool(name,args);
        }
    }
    static final class Mcp implements Read {
        private final Post post;
        private final String token;
        private final boolean voice;
        private String version;
        private int seq;
        Mcp(Post post, String token) throws Exception {
            this(post,token,false);
        }
        Mcp(Post post, String token, boolean voice) throws Exception {
            this(post,token,voice,null);
        }
        Mcp(Post post, String token, boolean voice,String initializedProtocol) throws Exception {
            this.post = post; this.token = token; this.voice = voice;
            if(initializedProtocol!=null) {
                if(!Arrays.asList(PROTOCOL,"2025-03-26","2025-11-25").contains(initializedProtocol))throw new IOException("protocol");
                version=initializedProtocol;return;
            }
            JSONObject init = rpc("initialize",obj("protocolVersion",PROTOCOL,"capabilities",obj(),
                    "clientInfo",obj("name",voice ? "NX1 Wechat Voice" : "NX1 Wechat Inbox","version","1")),false);
            version = init.getString("protocolVersion");
            if (!Arrays.asList(PROTOCOL, "2025-03-26", "2025-11-25").contains(version)) throw new IOException("protocol");
            rpc("notifications/initialized",obj(),true);
        }
        String protocolVersion(){return version;}
        private JSONObject rpc(String method, JSONObject args, boolean notify) throws Exception {
            JSONObject body = obj("jsonrpc","2.0","method",method,"params",args);
            if (!notify) body.put("id",++seq);
            requireReadOnlyRpc(body.toString());
            JSONObject r = post.call(RESOURCE,"application/json",body.toString(),token,version);
            if (notify) return r;
            if (!"2.0".equals(r.getString("jsonrpc")) || r.getInt("id") != seq || r.has("error")) throw new IOException("rpc");
            return r.getJSONObject("result");
        }
        public JSONObject tool(String name, JSONObject args) throws Exception {
            if (!(voice ? VOICE : READ).contains(name)) throw new IOException("tool_not_allowed");
            JSONObject r = rpc("tools/call", obj("name",name,"arguments",args),false);
            if (r.optBoolean("isError")) {
                JSONObject error=r.optJSONObject("structuredContent");
                if("wechat_get_voice_inbox_page".equals(name)&&error!=null) {
                    String code=error.optString("error","");
                    if(Arrays.asList("voice_inbox_timeout","voice_inbox_account_unverified","voice_inbox_access_revoked",
                            "voice_inbox_cursor_expired","voice_inbox_invalid_cursor","voice_inbox_source_unavailable").contains(code))throw new IOException(code);
                }
                if("wechat_get_voice_contact_candidates".equals(name)&&error!=null) {
                    String code=error.optString("error","");
                    if(Arrays.asList("voice_contacts_timeout","voice_contacts_account_unverified","voice_contacts_access_revoked",
                            "voice_contacts_source_unavailable","voice_contacts_invalid_query").contains(code))throw new IOException(code);
                }
                throw new IOException("tool_failed");
            }
            return r.getJSONObject("structuredContent");
        }
    }
}
