package io.seagull.nx1.display;

import java.io.IOException;
import java.util.HashSet;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.JSONArray;
import org.json.JSONObject;

/** One explicit owner utterance and one caller-persisted request key; never an inbox automation. */
final class WechatVoice {
    private static final Pattern COMMAND = Pattern.compile(
            "^[ \\t]*(?:(?i:hey[ \\t]+rayneo)[ \\t]*[，,、：:]?[ \\t]*)?给([^\\r\\n]{1,40}?)发微信说([\\s\\S]+)$");
    private static final long BUDGET_MS = 12000;
    private static final int MAX_PAGES = 3;
    interface Clock {
        long now();
        void sleep(long millis) throws InterruptedException;
    }
    private static final Clock CLOCK = new Clock() {
        public long now() { return System.nanoTime() / 1000000; }
        public void sleep(long millis) throws InterruptedException { Thread.sleep(millis); }
    };
    static final class Command {
        final String recipient, text;
        Command(String recipient, String text) { this.recipient = recipient; this.text = text; }
    }

    static Command parse(String utterance) {
        if (utterance == null || utterance.length() > 4096 || !validUnicode(utterance)) return null;
        Matcher match = COMMAND.matcher(utterance);
        if (!match.matches()) return null;
        String recipient = match.group(1).trim(), text = match.group(2);
        if (recipient.isEmpty() || text.trim().isEmpty() || recipient.indexOf('\u0000') >= 0 || text.indexOf('\u0000') >= 0) return null;
        // Punctuation, quotes, spaces and line breaks in the owner's message are not rewritten.
        return new Command(recipient, text);
    }

    static JSONObject execute(WechatWire.Read api, String utterance, String requestId, boolean sendGrant) throws Exception {
        return execute(api, utterance, requestId, sendGrant, CLOCK);
    }

    static JSONObject execute(WechatWire.Read api, String utterance, String requestId, boolean sendGrant, Clock clock) throws Exception {
        return execute(api, parse(utterance), requestId, sendGrant, clock);
    }

    /** Command is created only from a validated original-ASR span by the typed Provider route. */
    static JSONObject execute(WechatWire.Read api, Command command, String requestId, boolean sendGrant) throws Exception {
        return execute(api, command, requestId, sendGrant, CLOCK);
    }

    static JSONObject execute(WechatWire.Read api, Command command, String requestId, boolean sendGrant, Clock clock) throws Exception {
        if (!WechatWritePolicy.SEND_ENABLED) return WechatWritePolicy.denied(requestId);
        if (!sendGrant) return result("send_authorization_required", false, "", "", requestId, "微信发送还没授权，本条未发送。");
        if (requestId == null || !requestId.matches("[A-Za-z0-9._~-]{8,128}")) {
            return result("invalid_request_id", false, "", "", "", "发送请求编号无效，本条未发送。");
        }
        if (command == null) return result("unhandled_command", false, "", "", requestId, "请说给谁发微信和完整内容，本条未发送。");
        long deadline = clock.now() + BUDGET_MS;
        String chat = "";
        try {
            Set<String> matches = new HashSet<>(), cursors = new HashSet<>();
            String cursor = null;
            for (int page = 0; page < MAX_PAGES; page++) {
                check(clock, deadline);
                JSONObject args = obj("query", command.recipient, "limit", 200);
                if (cursor != null) args.put("cursor", cursor);
                JSONObject found = api.tool("wechat_search_contacts", args);
                if (found == null || found.has("coverage") && (found.optJSONObject("coverage") == null
                        || !Boolean.FALSE.equals(found.getJSONObject("coverage").opt("partial")))) {
                    return result("contacts_incomplete", false, "", "", requestId, "联系人查询不完整，本条未发送。");
                }
                JSONArray items = found.getJSONArray("items");
                if (items.length() > 200) throw new IOException("contact page limit");
                for (int i = 0; i < items.length(); i++) {
                    JSONObject item = items.getJSONObject(i);
                    String id = string(item, "id");
                    if (!id.matches("[A-Za-z0-9_][A-Za-z0-9_@.-]{0,255}")) throw new IOException("invalid contact");
                    if (item.has("username") && !item.isNull("username") && !id.equals(string(item, "username"))) throw new IOException("contact mismatch");
                    if (id.endsWith("@chatroom") || item.has("roomId") || "group".equals(string(item, "kind"))) continue;
                    if (command.recipient.equals(string(item, "nickname")) || command.recipient.equals(string(item, "remark"))) matches.add(id);
                }
                if (matches.size() > 1) return result("recipient_ambiguous", false, "", "", requestId, "有多个同名联系人，本条未发送。");
                Object next = found.opt("nextCursor");
                if (next == null || next == JSONObject.NULL) { cursor = null; break; }
                if (!(next instanceof String) || ((String)next).isEmpty() || ((String)next).length() > 8192
                        || !cursors.add((String)next)) throw new IOException("invalid cursor");
                cursor = (String)next;
            }
            if (cursor != null) return result("contacts_incomplete", false, "", "", requestId, "联系人查询未完成，本条未发送。");
            if (matches.isEmpty()) return result("recipient_not_found", false, "", "", requestId, "没找到完全同名的联系人，本条未发送。");
            chat = matches.iterator().next();
            return sendTo(api, chat, command.recipient, command.text, requestId, clock, deadline);
        } catch (InterruptedException cancelled) {
            Thread.currentThread().interrupt();
            return result("cancelled_before_send", false, chat, "", requestId, "发送已取消，本条未发送。");
        } catch (Exception failure) {
            return result("preflight_failed", false, chat, "", requestId, "微信或联系人暂时无法核对，本条未发送。");
        }
    }

    /** Caller binds an explicitly selected conversation/body and persists the request key before this call. */
    static JSONObject executeDirect(WechatWire.Read api, String chat, String label, String body,
            String requestId, boolean sendGrant) throws Exception {
        return executeDirect(api, chat, label, body, requestId, sendGrant, CLOCK);
    }

    static JSONObject executeDirect(WechatWire.Read api, String chat, String label, String body,
            String requestId, boolean sendGrant, Clock clock) throws Exception {
        if (!WechatWritePolicy.SEND_ENABLED) return WechatWritePolicy.denied(requestId);
        if (!sendGrant) return result("send_authorization_required", false, "", "", requestId, "微信发送还没授权，本条未发送。");
        if (requestId == null || !requestId.matches("[A-Za-z0-9._~-]{8,128}")) {
            return result("invalid_request_id", false, "", "", "", "发送请求编号无效，本条未发送。");
        }
        if (chat == null || !chat.matches("[A-Za-z0-9_][A-Za-z0-9_@.-]{0,255}")
                || chat.toLowerCase(java.util.Locale.ROOT).endsWith("@chatroom")
                || label == null || label.trim().isEmpty() || label.length() > 256
                || label.indexOf('\u0000') >= 0 || !validUnicode(label)) {
            return result("invalid_recipient", false, "", "", requestId, "会话信息无效，本条未发送。");
        }
        if (body == null || body.trim().isEmpty() || body.length() > 4096
                || body.indexOf('\u0000') >= 0 || !validUnicode(body)) {
            return result("unhandled_command", false, chat, "", requestId, "请说完整发送内容，本条未发送。");
        }
        return sendTo(api, chat, label, body, requestId, clock, clock.now() + BUDGET_MS);
    }

    private static JSONObject sendTo(WechatWire.Read api, String chat, String label, String body,
            String requestId, Clock clock, long deadline) throws Exception {
        if (!WechatWritePolicy.SEND_ENABLED) return WechatWritePolicy.denied(requestId);
        String approval = "";
        boolean submitted = false;
        try {
            check(clock, deadline);
            JSONObject policy = api.tool("wechat_list_send_whitelist", obj("chatId", chat));
            if (policy == null || !chat.equals(string(policy, "chatId"))) throw new IOException("policy mismatch");
            if (!Boolean.TRUE.equals(policy.opt("clientSendAuthorized")) || !Boolean.TRUE.equals(policy.opt("directTextAuthorized"))
                    || !"direct".equals(string(policy, "mode")) || !"direct".equals(string(policy, "textSendAvailability"))) {
                String message = "wechat_unavailable".equals(string(policy, "textSendAvailability"))
                        ? "微信当前不在线，本条未发送。" : "这个会话没有直接发送权限，本条未发送。";
                return result("direct_send_unavailable", false, chat, "", requestId, message);
            }
            check(clock, deadline);
            JSONObject send = obj("chatId", chat, "text", body, "idempotencyKey", requestId, "requireDirect", true);
            submitted = true;
            JSONObject receipt = api.tool("wechat_send_message", send);
            if (!bound(receipt, chat, requestId, null)) return uncertain(chat, "", requestId);
            String receiptApproval = string(receipt, "approvalId");
            approval = receiptApproval.matches("[A-Za-z0-9_-]{24}") ? receiptApproval : "";
            JSONObject outcome = terminal(receipt, label, chat, approval, requestId);
            if (outcome != null) return outcome;
            if (!approval.matches("[A-Za-z0-9_-]{24}")) return uncertain(chat, "", requestId);
            for (int attempt = 0; attempt < 2; attempt++) {
                check(clock, deadline);
                clock.sleep(250);
                check(clock, deadline);
                receipt = api.tool("wechat_get_send_status", obj("approvalId", approval));
                if (!bound(receipt, chat, requestId, approval)) return uncertain(chat, approval, requestId);
                outcome = terminal(receipt, label, chat, approval, requestId);
                if (outcome != null) return outcome;
            }
            return uncertain(chat, approval, requestId);
        } catch (InterruptedException cancelled) {
            Thread.currentThread().interrupt();
            return submitted ? uncertain(chat, approval, requestId)
                    : result("cancelled_before_send", false, chat, "", requestId, "发送已取消，本条未发送。");
        } catch (Exception failure) {
            return submitted ? uncertain(chat, approval, requestId)
                    : result("preflight_failed", false, chat, "", requestId, "微信或联系人暂时无法核对，本条未发送。");
        }
    }

    private static boolean bound(JSONObject receipt, String chat, String key, String approval) {
        if (receipt == null || !key.equals(string(receipt, "idempotencyKey"))) return false;
        // get_send_status omits chatId. Its two identifiers must match the original chat-bound receipt.
        if (approval == null) return chat.equals(string(receipt, "chatId"));
        return approval.equals(string(receipt, "approvalId"))
                && (!receipt.has("chatId") || chat.equals(string(receipt, "chatId")));
    }

    private static JSONObject terminal(JSONObject receipt, String name, String chat, String approval, String key) throws Exception {
        Object sent = receipt.opt("sent");
        String delivery = string(receipt, "deliveryStatus");
        if (Boolean.TRUE.equals(sent) && "sent".equals(delivery) && !approval.isEmpty()
                && "direct".equals(string(receipt, "authorizationMode"))
                && Boolean.FALSE.equals(receipt.opt("ownerConfirmationRequired"))) {
            return result("sent", true, chat, approval, key, "微信已发给" + name + "。");
        }
        if (Boolean.FALSE.equals(sent) && ("not_sent".equals(delivery) || "not_submitted".equals(delivery))) {
            return result("not_sent", false, chat, approval, key, "微信未发送，请在手机查看原因。");
        }
        return null;
    }

    private static void check(Clock clock, long deadline) throws IOException {
        if (clock.now() >= deadline) throw new IOException("request timeout");
    }
    private static boolean validUnicode(String text) {
        for (int i = 0; i < text.length(); i++) {
            char value = text.charAt(i);
            if (Character.isHighSurrogate(value)) {
                if (++i >= text.length() || !Character.isLowSurrogate(text.charAt(i))) return false;
            } else if (Character.isLowSurrogate(value)) return false;
        }
        return true;
    }
    private static String string(JSONObject object, String key) {
        Object value = object.opt(key);
        return value instanceof String ? (String)value : "";
    }
    private static JSONObject uncertain(String chat, String approval, String key) throws Exception {
        return result("unconfirmed", null, chat, approval, key, "微信是否发出还未确认，没有重复发送。");
    }
    private static JSONObject result(String state, Boolean sent, String chat, String approval, String key, String text) throws Exception {
        return obj("state", state, "sent", sent == null ? JSONObject.NULL : sent,
                "chatId", chat, "approvalId", approval, "idempotencyKey", key == null ? "" : key, "display_text", text);
    }
    private static JSONObject obj(Object... values) throws Exception {
        JSONObject object = new JSONObject();
        for (int i = 0; i < values.length; i += 2) object.put((String)values[i], values[i + 1]);
        return object;
    }
}
