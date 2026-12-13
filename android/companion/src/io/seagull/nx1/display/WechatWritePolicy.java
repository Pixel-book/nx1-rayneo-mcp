package io.seagull.nx1.display;

import org.json.JSONObject;

/** Compile-time study build policy. There is no preference, intent or remote override. */
final class WechatWritePolicy {
    static final boolean SEND_ENABLED = false;
    static final String NOTICE = "学习稳定版仅支持读取和本机草稿，微信发送已关闭。";
    private WechatWritePolicy() { }
    static boolean isSendAction(String action) {
        return "wechat_send".equals(action) || "wechat_send_draft".equals(action);
    }
    static JSONObject denied(String requestId) throws Exception {
        return new JSONObject().put("state", "not_sent").put("sent", false)
                .put("idempotencyKey", requestId == null ? "" : requestId)
                .put("chatId", "").put("approvalId", "").put("cached", false)
                .put("storage_persisted", false).put("display_text", NOTICE);
    }
}
