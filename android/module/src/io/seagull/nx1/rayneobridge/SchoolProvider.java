package io.seagull.nx1.rayneobridge;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.Binder;
import android.os.Bundle;
import android.os.Process;
import android.os.SystemClock;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.util.Locale;
import javax.crypto.KeyGenerator;
import javax.crypto.Mac;
import javax.crypto.SecretKey;
import javax.net.ssl.HttpsURLConnection;

/** Runs under the module APK's own UID. All arguments, tools and network destinations are fixed. */
public final class SchoolProvider extends ContentProvider {
    private static final String ENDPOINT = io.seagull.nx1.config.PublicConfig.PHONE_SCHOOL_ENDPOINT;
    private static final String ALIAS = "owner_school_query_v1";
    private static final String PROTOCOL = "2025-06-18";

    @Override public boolean onCreate() { return true; }

    @Override public Bundle call(String method, String arg, Bundle extras) {
        if (Binder.getCallingUid() != Process.myUid()) {
            getContext().enforceCallingPermission("android.permission.DUMP", "Device administration required");
        }
        Bundle answer = new Bundle();
        long identity = Binder.clearCallingIdentity();
        try {
            if (extras != null && !extras.isEmpty()) {
                throw new QueryError("unexpected_arguments");
            }
            if ("enrollment_fingerprint".equals(method)) {
                if (arg != null) throw new QueryError("unexpected_arguments");
                byte[] digest = MessageDigest.getInstance("SHA-256").digest(bearer(true).getBytes(StandardCharsets.US_ASCII));
                StringBuilder hex = new StringBuilder(64);
                for (byte b : digest) hex.append(String.format(Locale.ROOT, "%02x", b & 255));
                answer.putString("fingerprint", hex.toString());
            } else if ("answer_question".equals(method)) {
                if (!isSchoolQuestion(arg)) throw new QueryError("unhandled_question");
                answer = querySchool("admin_text");
            } else if ("host_read_status".equals(method) || "enable_host_read".equals(method)
                    || "disable_host_read".equals(method)) {
                if (arg != null) throw new QueryError("unexpected_arguments");
                if (!"host_read_status".equals(method)) {
                    try {
                        SchoolHostAccess.setEnabled(getContext(), "enable_host_read".equals(method));
                    } catch (SecurityException | IllegalStateException e) {
                        throw new QueryError("host_grant_change_failed");
                    }
                }
                answer.putString("result", SchoolHostAccess.status(getContext()).toString());
            } else {
                throw new QueryError("unknown_operation");
            }
        } catch (QueryError e) {
            answer.putString("error", e.getMessage());
        } catch (IOException e) {
            answer.putString("error", "device_key_unavailable");
        } catch (GeneralSecurityException e) {
            answer.putString("error", "device_key_unavailable");
        } catch (JSONException e) {
            answer.putString("error", "invalid_device_status");
        } finally {
            Binder.restoreCallingIdentity(identity);
        }
        return answer;
    }

    private static Bundle querySchool(String entry) {
        Bundle answer = new Bundle();
        try {
            answer.putString("result", nextClass(entry).toString());
        } catch (QueryError e) {
            answer.putString("error", e.getMessage());
        } catch (SocketTimeoutException e) {
            answer.putString("error", "gateway_timeout");
        } catch (IOException e) {
            answer.putString("error", "gateway_unreachable");
        } catch (GeneralSecurityException e) {
            answer.putString("error", "device_key_unavailable");
        } catch (JSONException e) {
            answer.putString("error", "invalid_gateway_response");
        }
        return answer;
    }

    private static boolean isSchoolQuestion(String question) {
        if (question == null || question.length() > 64) return false;
        return question.trim().matches("(?i)(?:hey\\s+rayneo[，,、：:\\s]*)?我下节课是什么[？?。]?");
    }

    static synchronized String bearer(boolean enroll) throws GeneralSecurityException, IOException {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        SecretKey key = (SecretKey) store.getKey(ALIAS, null);
        if (key == null) {
            if (!enroll) throw new QueryError("device_not_enrolled");
            KeyGenerator gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_HMAC_SHA256, "AndroidKeyStore");
            gen.init(new KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_SIGN).setKeySize(256).build());
            key = gen.generateKey();
        }
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(key);
        return Base64.encodeToString(mac.doFinal(ENDPOINT.getBytes(StandardCharsets.US_ASCII)),
                Base64.URL_SAFE | Base64.NO_PADDING | Base64.NO_WRAP);
    }

    private static JSONObject nextClass(String entry) throws IOException, GeneralSecurityException, JSONException {
        String auth = bearer(false);
        long deadline = SystemClock.elapsedRealtime() + 20000;
        JSONObject init = new JSONObject().put("protocolVersion", PROTOCOL).put("capabilities", new JSONObject())
                .put("clientInfo", new JSONObject().put("name", "NX1 module").put("version", "0.2.6"));
        JSONObject response = exchange(auth, deadline, "initialize", 1, init, null);
        if (!PROTOCOL.equals(response.getString("protocolVersion"))) throw new QueryError("protocol_unsupported");
        exchange(auth, deadline, "notifications/initialized", 0, null, null);
        JSONObject params = new JSONObject().put("name", "school_next_class").put("arguments", new JSONObject());
        JSONObject reply = exchange(auth, deadline, "tools/call", 2, params, entry);
        if (reply.optBoolean("isError")) throw new QueryError("school_query_failed");
        JSONArray content = reply.getJSONArray("content");
        if (content.length() != 1 || !"text".equals(content.getJSONObject(0).getString("type"))) {
            throw new QueryError("invalid_gateway_response");
        }
        JSONObject data = new JSONObject(content.getJSONObject(0).getString("text"));
        String receipt = data.getString("query_receipt");
        String text = data.getString("display_text");
        if (!receipt.matches("[a-f0-9]{32}") || text.isEmpty() || text.length() > 1000) {
            throw new QueryError("invalid_gateway_response");
        }
        JSONObject result = new JSONObject().put("query_receipt", receipt).put("display_text", text)
                .put("source_state", data.getString("state")).put("module_uid", Process.myUid());
        if (!data.isNull("reason")) result.put("reason", data.getString("reason"));
        return result;
    }

    private static JSONObject exchange(String auth, long deadline, String method, int id, JSONObject params, String entry)
            throws IOException, JSONException {
        JSONObject envelope = new JSONObject().put("jsonrpc", "2.0").put("method", method);
        if (id != 0) envelope.put("id", id);
        if (params != null) envelope.put("params", params);
        byte[] body = envelope.toString().getBytes(StandardCharsets.UTF_8);
        HttpsURLConnection conn = (HttpsURLConnection) new URL(ENDPOINT).openConnection();
        try {
            conn.setConnectTimeout(Math.min(6000, remaining(deadline)));
            conn.setReadTimeout(remaining(deadline));
            conn.setInstanceFollowRedirects(false);
            conn.setUseCaches(false);
            conn.setRequestMethod("POST");
            conn.setDoOutput(true);
            conn.setFixedLengthStreamingMode(body.length);
            conn.setRequestProperty("Content-Type", "application/json");
            conn.setRequestProperty("Accept", "application/json, text/event-stream");
            conn.setRequestProperty("MCP-Protocol-Version", PROTOCOL);
            conn.setRequestProperty("Authorization", "Bearer " + auth);
            if (entry != null) conn.setRequestProperty("X-NX1-School-Entry", entry);
            try (OutputStream out = conn.getOutputStream()) { out.write(body); }
            conn.setReadTimeout(remaining(deadline));
            int status = conn.getResponseCode();
            if (status == 401 || status == 403) throw new QueryError("device_authorization_denied");
            if (id == 0 && (status == 202 || status == 204)) return null;
            if (id == 0 || status != 200) throw new QueryError("gateway_http_" + status);
            try (InputStream in = conn.getInputStream()) {
                ByteArrayOutputStream bytes = new ByteArrayOutputStream();
                byte[] buf = new byte[2048];
                int size;
                while ((size = in.read(buf)) != -1) {
                    remaining(deadline);
                    if (bytes.size() + size > 32000) throw new QueryError("invalid_gateway_response");
                    bytes.write(buf, 0, size);
                }
                JSONObject result = new JSONObject(bytes.toString("UTF-8"));
                if (!"2.0".equals(result.getString("jsonrpc")) || result.getInt("id") != id || result.has("error")) {
                    throw new QueryError("invalid_gateway_response");
                }
                return result.getJSONObject("result");
            }
        } finally {
            conn.disconnect();
        }
    }

    private static int remaining(long deadline) throws SocketTimeoutException {
        long ms = deadline - SystemClock.elapsedRealtime();
        if (ms <= 0) throw new SocketTimeoutException();
        return (int) ms;
    }

    private static final class QueryError extends IOException {
        QueryError(String msg) { super(msg); }
    }

    @Override public Cursor query(Uri uri, String[] projection, String selection, String[] args, String sort) {
        if (!SchoolHostAccess.URI.equals(uri)) throw new IllegalArgumentException("unknown_resource");
        if (selection != null || args != null || sort != null
                || (projection != null && (projection.length != 1 || !"result".equals(projection[0])))) {
            throw new IllegalArgumentException("unexpected_arguments");
        }
        int uid = Binder.getCallingUid();
        int pid = Binder.getCallingPid();
        String caller = getCallingPackage();
        SchoolHostAccess.requireReader(getContext(), pid, uid, caller);
        long identity = Binder.clearCallingIdentity();
        Bundle answer;
        try {
            answer = querySchool("host_uri");
        } finally {
            Binder.restoreCallingIdentity(identity);
        }
        SchoolHostAccess.requireReader(getContext(), pid, uid, caller);
        MatrixCursor cursor = new MatrixCursor(new String[]{"result"}, 1);
        String result = answer.getString("result");
        if (result == null) {
            try {
                result = new JSONObject().put("error", answer.getString("error")).toString();
            } catch (JSONException e) {
                throw new IllegalStateException(e);
            }
        }
        cursor.addRow(new Object[]{result});
        return cursor;
    }
    @Override public String getType(Uri u) { return null; }
    @Override public Uri insert(Uri u, ContentValues v) { throw new UnsupportedOperationException(); }
    @Override public int delete(Uri u, String s, String[] a) { throw new UnsupportedOperationException(); }
    @Override public int update(Uri u, ContentValues v, String s, String[] a) { throw new UnsupportedOperationException(); }
}
