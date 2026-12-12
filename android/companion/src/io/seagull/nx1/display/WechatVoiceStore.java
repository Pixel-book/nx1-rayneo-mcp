package io.seagull.nx1.display;

import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.DatabaseErrorHandler;
import android.database.sqlite.SQLiteDatabase;
import android.database.sqlite.SQLiteOpenHelper;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONObject;

/** Durable one-shot reservations. Message and utterance plaintext never enter this database. */
final class WechatVoiceStore extends SQLiteOpenHelper {
    static final String DATABASE = "wechat_voice_v1.db";
    static final int FULL_LIMIT = 512, TOTAL_LIMIT = 16384;
    static final long DETAIL_TTL_MS = 86400000L;
    private static final AtomicBoolean CORRUPT = new AtomicBoolean();
    private final File corruptionMarker;

    static final class Reservation {
        final boolean created;
        final JSONObject result;
        Reservation(boolean created, JSONObject result) { this.created=created; this.result=result; }
    }

    WechatVoiceStore(Context context) {
        super(context, DATABASE, null, 1, corruptionHandler(context));
        corruptionMarker = new File(context.getDatabasePath(DATABASE).getPath()+".blocked");
        setWriteAheadLoggingEnabled(true);
    }
    private static DatabaseErrorHandler corruptionHandler(Context context) {
        final File marker = new File(context.getDatabasePath(DATABASE).getPath()+".blocked");
        return database -> {
            CORRUPT.set(true);
            try (FileOutputStream out = new FileOutputStream(marker)) { out.write(1); out.getFD().sync(); }
            catch (IOException ignored) { /* The process remains closed to further sends. */ }
            try { database.close(); } catch (RuntimeException ignored) { }
            // Do not use Android's default corruption handler: deleting IDs could resend a message.
        };
    }
    @Override public void onConfigure(SQLiteDatabase db) { db.execSQL("PRAGMA synchronous=FULL"); }
    @Override public void onCreate(SQLiteDatabase db) {
        db.execSQL("CREATE TABLE requests (request_id TEXT PRIMARY KEY, utterance_hash TEXT NOT NULL, "
                +"created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL, phase TEXT NOT NULL, "
                +"state TEXT NOT NULL, sent INTEGER NOT NULL, chat_id TEXT, approval_id TEXT, payload_hash TEXT)");
    }
    @Override public void onUpgrade(SQLiteDatabase db, int before, int after) {
        throw new IllegalStateException("voice_store_upgrade_required");
    }
    private SQLiteDatabase database() throws IOException {
        if (CORRUPT.get() || corruptionMarker.exists()) throw new IOException("voice_store_unavailable");
        return getWritableDatabase();
    }
    static boolean validId(String id) { return id != null && id.matches("vx-[0-9a-f]{64}"); }
    private static void requireId(String id) {
        if (!validId(id)) throw new IllegalArgumentException("invalid_request_id");
    }

    Reservation reserve(String id, String utterance, long nowMs) throws Exception {
        requireId(id);
        if (utterance == null || utterance.isEmpty() || utterance.length()>4096) throw new IllegalArgumentException("invalid_utterance");
        String fingerprint = digest(utterance);
        SQLiteDatabase db = database();
        db.beginTransaction();
        try {
            compact(db, nowMs);
            try (Cursor row = find(db,id)) {
                if (row.moveToFirst()) {
                    JSONObject saved = snapshot(row,true);
                    if (!fingerprint.equals(row.getString(row.getColumnIndexOrThrow("utterance_hash")))) {
                        saved = outcome("request_conflict", null, id, "", "", true);
                    }
                    db.setTransactionSuccessful();
                    return new Reservation(false,saved);
                }
            }
            long full = count(db,"phase != 'tombstone'"), total = count(db,"1");
            if (full >= FULL_LIMIT || total >= TOTAL_LIMIT) {
                db.setTransactionSuccessful();
                return new Reservation(false,outcome("store_full",false,id,"","",false));
            }
            ContentValues values = new ContentValues();
            values.put("request_id",id); values.put("utterance_hash",fingerprint);
            values.put("created_ms",nowMs); values.put("updated_ms",nowMs);
            values.put("phase","reserved"); values.put("state","unconfirmed"); values.put("sent",-1);
            db.insertOrThrow("requests",null,values);
            db.setTransactionSuccessful();
            return new Reservation(true,outcome("unconfirmed",null,id,"","",false));
        } finally { db.endTransaction(); }
    }

    JSONObject status(String id) throws Exception {
        requireId(id);
        try (Cursor row = find(database(),id)) {
            return row.moveToFirst() ? snapshot(row,true) : outcome("not_found",null,id,"","",true);
        }
    }

    void markSubmitted(String id, JSONObject sendArgs, long nowMs) throws Exception {
        requireId(id);
        if (sendArgs == null || sendArgs.length()!=4 || !id.equals(string(sendArgs,"idempotencyKey"))
                || !Boolean.TRUE.equals(sendArgs.opt("requireDirect"))) throw new IllegalArgumentException("invalid_send_binding");
        String chat = string(sendArgs,"chatId"), body = string(sendArgs,"text");
        if (!chat.matches("[A-Za-z0-9_][A-Za-z0-9_@.-]{0,255}") || chat.endsWith("@chatroom") || body.trim().isEmpty()) {
            throw new IllegalArgumentException("invalid_send_binding");
        }
        ContentValues values = new ContentValues();
        values.put("phase","submitted"); values.put("chat_id",chat); values.put("updated_ms",nowMs);
        values.put("payload_hash",digest(new org.json.JSONArray().put(chat).put(body).put(id).put(true).toString()));
        // This single conditional statement commits before the caller may invoke the network tool.
        if (database().update("requests",values,"request_id=? AND phase='reserved' AND payload_hash IS NULL",new String[]{id}) != 1) {
            throw new IOException("send_already_reserved");
        }
    }

    JSONObject finish(String id, JSONObject reply, long nowMs) throws Exception {
        requireId(id);
        SQLiteDatabase db=database();
        db.beginTransaction();
        try (Cursor row=find(db,id)) {
            if (!row.moveToFirst()) throw new IOException("request_not_reserved");
            String phase=row.getString(row.getColumnIndexOrThrow("phase"));
            if ("complete".equals(phase)||"tombstone".equals(phase)) {
                db.setTransactionSuccessful(); return snapshot(row,true);
            }
            String chat=value(row,"chat_id"), approval="";
            Object sent=reply==null?null:reply.opt("sent");
            String state=reply==null?"unconfirmed":string(reply,"state");
            if (reply==null || !id.equals(string(reply,"idempotencyKey"))
                    || (!chat.isEmpty()&&!chat.equals(string(reply,"chatId")))) sent=null;
            if (Boolean.TRUE.equals(sent)&&(!"submitted".equals(phase)||chat.isEmpty()||!"sent".equals(state))) sent=null;
            if (reply!=null) {
                String candidate=string(reply,"approvalId");
                if(candidate.matches("[A-Za-z0-9_-]{24}"))approval=candidate;
            }
            Boolean finalSent=sent instanceof Boolean?(Boolean)sent:null;
            if(finalSent==null)state="unconfirmed";
            else if(finalSent)state="sent";
            else if(!state.matches("[a-z_]{1,64}")||"sent".equals(state)||"unconfirmed".equals(state))state="not_sent";
            ContentValues values=new ContentValues();
            values.put("phase",finalSent==null?"unconfirmed":"complete");
            values.put("state",state);values.put("sent",finalSent==null?-1:finalSent?1:0);
            values.put("approval_id",approval);values.put("updated_ms",nowMs);
            db.update("requests",values,"request_id=?",new String[]{id});
            db.setTransactionSuccessful();
            return outcome(state,finalSent,id,chat,approval,false);
        } finally { db.endTransaction(); }
    }

    private static void compact(SQLiteDatabase db,long nowMs) {
        ContentValues values=new ContentValues();values.put("phase","tombstone");
        values.putNull("chat_id");values.putNull("approval_id");values.putNull("payload_hash");
        // IDs/fingerprints/sent survive forever. Pending and unknown results never expire.
        db.update("requests",values,"phase='complete' AND updated_ms<?",new String[]{Long.toString(nowMs-DETAIL_TTL_MS)});
    }
    private static long count(SQLiteDatabase db,String where) {
        try(Cursor row=db.rawQuery("SELECT COUNT(*) FROM requests WHERE "+where,null)){row.moveToFirst();return row.getLong(0);}
    }
    private static Cursor find(SQLiteDatabase db,String id) {
        return db.query("requests",null,"request_id=?",new String[]{id},null,null,null);
    }
    private static String value(Cursor row,String name) {
        int column=row.getColumnIndexOrThrow(name);return row.isNull(column)?"":row.getString(column);
    }
    private static JSONObject snapshot(Cursor row,boolean cached) throws Exception {
        int flag=row.getInt(row.getColumnIndexOrThrow("sent"));
        JSONObject result=outcome(value(row,"state"),flag<0?null:flag==1,value(row,"request_id"),
                value(row,"chat_id"),value(row,"approval_id"),cached);
        result.put("store_phase",value(row,"phase"));return result;
    }
    static JSONObject outcome(String state,Boolean sent,String id,String chat,String approval,boolean cached) throws Exception {
        String text;
        if(Boolean.TRUE.equals(sent))text=cached?"这条微信此前已确认发出。":"微信已确认发出。";
        else if("request_conflict".equals(state))text="同一请求编号对应不同内容，未再次执行。";
        else if("not_found".equals(state))text="没有找到这条请求的本机记录。";
        else if("store_full".equals(state))text="发送记录已满，本条未发送。";
        else if("send_authorization_required".equals(state))text="微信发送还没授权，本条未发送。";
        else if("recipient_ambiguous".equals(state))text="有多个同名联系人，本条未发送。";
        else if("recipient_not_found".equals(state))text="没找到完全同名的联系人，本条未发送。";
        else if("direct_send_unavailable".equals(state))text="这个会话暂时不能直接发送，本条未发送。";
        else if(sent==null)text="这条微信是否发出尚未确认，没有重复发送。";
        else text="本条微信未发送，请在手机查看状态。";
        return new JSONObject().put("state",state).put("sent",sent==null?JSONObject.NULL:sent)
                .put("chatId",chat).put("approvalId",approval).put("idempotencyKey",id)
                .put("cached",cached).put("display_text",text);
    }
    private static String string(JSONObject object,String key) {Object value=object.opt(key);return value instanceof String?(String)value:"";}
    private static String digest(String text) throws Exception {
        byte[] bytes=MessageDigest.getInstance("SHA-256").digest(text.getBytes(StandardCharsets.UTF_8));
        StringBuilder out=new StringBuilder(64);for(byte b:bytes)out.append(String.format(Locale.ROOT,"%02x",b&255));return out.toString();
    }
}
