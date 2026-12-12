package io.seagull.nx1.display;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import javax.net.ssl.HttpsURLConnection;

/** One explicit request to the user's own chat-completions endpoint. Runs off the UI thread. */
final class OwnModelClient {
    static String draft(String endpoint, String model, String apiKey, String selectedDemoText) throws IOException {
        String address = ServiceAddress.parse(endpoint);
        if (address.isEmpty() || model.trim().isEmpty() || model.length() > 160) {
            throw new IllegalArgumentException("请填写完整的 HTTPS 接口地址和模型名。");
        }
        if (selectedDemoText.trim().isEmpty() || selectedDemoText.length() > 4000) {
            throw new IllegalArgumentException("选中的样例内容为空或超过 4000 字。");
        }
        if (apiKey.length() > 4096 || !apiKey.matches("[!-~]*")) {
            throw new IllegalArgumentException("密钥中含有不支持的字符。");
        }
        HttpsURLConnection conn = (HttpsURLConnection) new URL(address).openConnection();
        try {
            conn.setRequestMethod("POST");
            conn.setInstanceFollowRedirects(false);
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(20000);
            conn.setUseCaches(false);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            conn.setRequestProperty("Accept", "application/json");
            if (!apiKey.isEmpty()) conn.setRequestProperty("Authorization", "Bearer " + apiKey);
            JSONArray messages = new JSONArray()
                    .put(new JSONObject().put("role", "system").put("content",
                            "根据用户给出的选中消息拟一条简短中文回复。只输出可编辑的草稿。"))
                    .put(new JSONObject().put("role", "user").put("content", selectedDemoText));
            byte[] data = new JSONObject().put("model", model.trim()).put("messages", messages)
                    .put("stream", false).toString().getBytes(StandardCharsets.UTF_8);
            conn.setFixedLengthStreamingMode(data.length);
            try (OutputStream out = conn.getOutputStream()) {
                out.write(data);
            }
            int status = conn.getResponseCode();
            if (status != 200) throw new IOException("模型服务返回 HTTP " + status);
            try (InputStream in = conn.getInputStream(); ByteArrayOutputStream buffer = new ByteArrayOutputStream()) {
                byte[] chunk = new byte[4096];
                int read;
                while ((read = in.read(chunk)) != -1) {
                    if (buffer.size() + read > 131072) throw new IOException("模型响应超过大小限制。");
                    buffer.write(chunk, 0, read);
                }
                JSONObject result = new JSONObject(new String(buffer.toByteArray(), StandardCharsets.UTF_8));
                Object content = result.getJSONArray("choices").getJSONObject(0)
                        .getJSONObject("message").get("content");
                if (!(content instanceof String)) throw new IOException("模型未返回文本草稿。");
                String text = ((String) content).trim();
                if (text.isEmpty() || text.length() > 2000) throw new IOException("回复为空或超过草稿长度。");
                return text;
            }
        } catch (JSONException e) {
            throw new IOException("模型响应缺少有效的草稿字段。");
        } finally {
            conn.disconnect();
        }
    }
}
