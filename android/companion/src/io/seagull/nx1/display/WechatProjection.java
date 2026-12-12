package io.seagull.nx1.display;

import org.json.*;
import java.io.IOException;
import java.time.Instant;
import java.util.*;

/** On-demand projection. A directory anchor identifies the latest message even at tied timestamps. */
final class WechatProjection {
    private final WechatWire.Read api;
    private final long start = System.nanoTime();
    private final List<ReplyInbox.Message> rows = new ArrayList<>();
    private boolean complete = true;
    private int chatsRead;
    WechatProjection(WechatWire.Read api) { this.api = api; }
    static final class Snapshot {
        final String account; final List<ReplyInbox.Message> rows; final boolean complete;
        Snapshot(String account, List<ReplyInbox.Message> rows, boolean complete) {
            this.account = account; this.rows = rows; this.complete = complete;
        }
    }
    static String string(JSONObject o, String k) {
        Object x = o.opt(k);
        return x instanceof String ? (String)x : "";
    }
    private String identity() throws Exception {
        JSONObject status = api.tool("wechat_get_connection_status",WechatWire.obj());
        String id = string(status,"accountId");
        if (!Boolean.TRUE.equals(status.opt("authenticated")) || !Boolean.TRUE.equals(status.opt("identityVerified"))
                || !"online".equals(string(status,"state")) || id.isEmpty()) throw new IOException("account not ready");
        return id;
    }
    private Set<String> allowed() throws Exception {
        JSONArray arr = api.tool("wechat_get_listening_rules",WechatWire.obj()).getJSONArray("items");
        Set<String> ids = new HashSet<>();
        for (int i = 0; i < arr.length(); i++) {
            JSONObject o = arr.getJSONObject(i);
            String id = string(o,"chatId");
            if (!id.isEmpty() && Boolean.TRUE.equals(o.opt("listen")) && o.isNull("error")
                    && !id.contains("@") && !id.startsWith("gh_") && !"filehelper".equals(id)) ids.add(id);
        }
        return ids;
    }
    private boolean inBudget() { return System.nanoTime() - start < 35_000_000_000L; }
    Snapshot load() throws Exception {
        String account = identity();
        Set<String> initial = allowed(), missing = new HashSet<>(initial);
        String cursor = "";
        Set<String> cursors = new HashSet<>();
        for (int page = 0; !missing.isEmpty() && page < 12 && inBudget(); page++) {
            JSONObject args = WechatWire.obj("limit",40,"includePreview",false);
            if (!cursor.isEmpty()) args.put("cursor",cursor);
            JSONObject listing = api.tool("wechat_list_chats",args);
            JSONObject coverage = listing.optJSONObject("coverage");
            if (coverage != null && coverage.optBoolean("partial")) complete = false;
            JSONArray entries = listing.getJSONArray("items");
            for (int i = 0; i < entries.length(); i++) {
                JSONObject chat = entries.getJSONObject(i);
                String id = string(chat,"id");
                if (!missing.remove(id)) continue;
                if (!chat.isNull("accountId") && !account.equals(string(chat,"accountId"))) { complete = false; continue; }
                String kind = string(chat,"kind").toLowerCase(Locale.ROOT);
                if (Arrays.asList("group","system","official","public").contains(kind)) continue;
                boolean direct = Arrays.asList("direct","private","single","individual","contact","friend","person","dm").contains(kind);
                if (!direct && !(kind.isEmpty() && id.startsWith("wxid_"))) { complete = false; continue; }
                if (chatsRead >= 16 || !inBudget()) { complete = false; continue; }
                JSONObject anchor = chat.optJSONObject("lastMessage");
                if (anchor == null || string(anchor,"id").isEmpty()) { complete = false; continue; }
                chatsRead++;
                ReplyInbox.Message latest = anchoredMessage(chat, anchor);
                if (latest == null) complete = false; else rows.add(latest);
            }
            if (missing.isEmpty()) break;
            cursor = string(listing,"nextCursor");
            if (cursor.isEmpty() || !cursors.add(cursor)) break;
        }
        if (!missing.isEmpty()) complete = false;
        if (!account.equals(identity())) throw new IOException("account changed");
        Set<String> finalAllowed = allowed();
        rows.removeIf(row -> !finalAllowed.contains(row.peer));
        if (!initial.equals(finalAllowed)) complete = false;
        return new Snapshot("stickos.wechat." + WechatWire.hash(WechatWire.RESOURCE + "\n" + account),rows,complete);
    }
    private ReplyInbox.Message anchoredMessage(JSONObject chat, JSONObject anchor) throws Exception {
        String id = string(chat,"id"), wanted = string(anchor,"id"), cursor = "";
        long anchorTime;
        try { anchorTime = Instant.parse(anchor.getString("createdAt")).toEpochMilli(); }
        catch (RuntimeException ex) { return null; }
        Set<String> cursors = new HashSet<>();
        for (int p = 0; p < 3 && inBudget(); p++) {
            JSONObject args = WechatWire.obj("chatId",id,"source","native","limit",1);
            if (!cursor.isEmpty()) args.put("cursor",cursor);
            JSONObject result = api.tool("wechat_get_messages",args);
            JSONObject coverage = result.optJSONObject("coverage");
            if (coverage != null && coverage.optBoolean("partial")) complete = false;
            JSONObject history = result.optJSONObject("historyCoverage");
            if (history != null && history.optJSONArray("reasons") != null
                    && history.getJSONArray("reasons").length() > 0) complete = false;
            JSONArray arr = result.getJSONArray("items");
            for (int i=0; i<arr.length(); i++) {
                JSONObject m = arr.getJSONObject(i);
                // A newer message arrived or the page order changed: return unknown on this read.
                if (!id.equals(string(m,"threadId")) || !wanted.equals(string(m,"id"))) return null;
                long time;
                try { time = Instant.parse(m.getString("createdAt")).toEpochMilli(); }
                catch (RuntimeException e) { return null; }
                if (time != anchorTime || !m.isNull("recalledAt")) return null;
                String dir = string(m,"direction");
                if (!"incoming".equals(dir) && !"outgoing".equals(dir)) return null;
                String label = string(chat,"displayName");
                // Use the outer author/direction only. Never read quote originals, cards or attachments.
                int type = m.optInt("type",-1);
                String text = type == 1 ? string(m,"body") : "";
                if (text.isEmpty()) text = type == 49 ? "引用或分享消息" : "非文字消息";
                if (text.codePointCount(0,text.length()) > 160) text = text.substring(0,text.offsetByCodePoints(0,160)) + "…";
                return new ReplyInbox.Message(id,label.isEmpty() ? id : label,text,time,0,
                        "outgoing".equals(dir),chat.optInt("unreadCount",-1) == 0);
            }
            cursor = string(result,"nextCursor");
            if (cursor.isEmpty() || !cursors.add(cursor)) return null;
        }
        return null;
    }
}
