package io.seagull.nx1.rayneobridge;

import android.os.Bundle;
import android.os.SystemClock;
import android.util.Log;
import org.json.JSONObject;
import java.io.OutputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.HttpsURLConnection;

/** Bounded event-only reports from the verified local host to the paired gateway. */
final class VoiceObservations {
    private static final Set<String> EVENTS = new HashSet<>(Arrays.asList(
            "asr_final", "nlp_seen", "diagnostic_replaced", "render_called",
            "response_complete", "error", "cancelled", "module_ready", "hook_ready", "hook_partial", "hook_unavailable",
            "asr_unmatched", "nlp_unmatched", "wechat_hook_ready", "wechat_hook_unavailable",
            "wechat_claimed", "wechat_completion_held", "wechat_result_ready", "wechat_reply_returned",
            "wechat_render_called", "wechat_completed", "wechat_cancelled", "wechat_deadline",
            "wechat_late_dropped", "wechat_failed", "semantic_hook_ready", "semantic_hook_unavailable",
            "semantic_metadata_ready", "semantic_metadata_hook_ready", "semantic_metadata_hook_unavailable", "semantic_probe_started", "semantic_probe_passed", "semantic_probe_native_error", "semantic_probe_failed",
            "semantic_probe_timeout", "semantic_probe_not_ready", "semantic_probe_skipped",
            "semantic_claimed", "semantic_result_ready", "semantic_reply_returned", "semantic_render_called",
            "semantic_cancelled", "semantic_deadline", "semantic_late_dropped", "semantic_failed", "semantic_original_restored", "semantic_asr_ready", "semantic_model_ready", "semantic_model_timeout", "semantic_model_not_ready", "semantic_model_rejected", "semantic_model_start_failed", "semantic_model_native_error", "semantic_model_invalid_output", "semantic_model_action_rejected", "semantic_model_bridge_failure", "semantic_model_incomplete", "semantic_completion_held", "semantic_completion_released", "semantic_closed_without_nlp", "semantic_executor_started",
            "semantic_gate_entered", "semantic_gate_partial", "semantic_gate_duplicate", "semantic_gate_sid", "semantic_gate_looper", "semantic_gate_input", "semantic_gate_dialog", "semantic_gate_link_auto", "semantic_gate_link_ali", "semantic_gate_link_rayneo", "semantic_gate_link_rayclaw", "semantic_gate_link_unknown", "semantic_gate_inactive", "semantic_gate_listener", "semantic_gate_capacity", "semantic_gate_accepted", "semantic_gate_exception", "semantic_native_asr_final", "semantic_nlp_dialog_mismatch"));
    private static final ThreadPoolExecutor WORKER = new ThreadPoolExecutor(0, 1, 15,
            TimeUnit.SECONDS, new ArrayBlockingQueue<>(16), r -> {
                Thread t = new Thread(r, "NX1VoiceReport");
                t.setDaemon(true);
                return t;
            });
    private static long window;
    private static int reports;

    static synchronized Bundle accept(String event, Bundle extras) {
        Bundle result = new Bundle();
        try {
            byte[] body = payload(event, extras);
            long now = SystemClock.elapsedRealtime();
            if (now - window >= 60_000) { window = now; reports = 0; }
            if (reports >= 64) throw new IllegalStateException();
            WORKER.execute(() -> send(body));
            reports++;
            result.putBoolean("queued", true);
        } catch (Exception e) {
            result.putBoolean("queued", false);
        }
        return result;
    }

    static byte[] payload(String event, Bundle extras) throws Exception {
        if (!EVENTS.contains(event) || extras == null
                || !(extras.get("turn") instanceof String) || !(extras.get("sequence") instanceof Integer))
            throw new IllegalArgumentException();
        String turn = extras.getString("turn");
        int sequence = extras.getInt("sequence");
        if (!turn.matches("[a-f0-9]{16}") || sequence < 0 || sequence > 1_000_000) throw new IllegalArgumentException();
        JSONObject result = new JSONObject().put("event", event).put("turn", turn).put("sequence", sequence);
        if (extras.containsKey("failure_code")) {
            if (extras.size() != 3 || !("semantic_probe_failed".equals(event) || "semantic_model_action_rejected".equals(event))
                    || !(extras.get("failure_code") instanceof String)
                    || !ProbeFailureCodes.isAllowed(extras.getString("failure_code"))) throw new IllegalArgumentException();
            result.put("failure_code", extras.getString("failure_code"));
        } else if (extras.size() != 2) {
            boolean cloud = extras.containsKey("cloud_code");
            if (extras.size() != (cloud ? 5 : 4)
                    || !event.matches("semantic_(?:model_(timeout|not_ready|rejected|start_failed|native_error|invalid_output|action_rejected|bridge_failure|incomplete)|probe_(native_error|failed|timeout|not_ready|skipped))")
                    || !(extras.get("native_code") instanceof Integer) || !(extras.get("error_stage") instanceof String))
                throw new IllegalArgumentException();
            int nativeCode = extras.getInt("native_code");
            String stage = extras.getString("error_stage");
            if (!stage.matches("init|start|response")) throw new IllegalArgumentException();
            result.put("native_code", nativeCode).put("error_stage", stage);
            if (cloud) {
                if ((nativeCode != 8001 && nativeCode != 1009) || !(extras.get("cloud_code") instanceof String)
                        || !extras.getString("cloud_code").matches("[A-Za-z0-9_.:-]{1,64}")) throw new IllegalArgumentException();
                result.put("cloud_code", extras.getString("cloud_code"));
            }
        }
        byte[] body = result.toString().getBytes(StandardCharsets.UTF_8);
        if (body.length > 256) throw new IllegalArgumentException();
        return body;
    }

    private static void send(byte[] body) {
        HttpsURLConnection connection = null;
        try {
            String token = SchoolProvider.bearer(false);
            connection = (HttpsURLConnection) new URL(
                    io.seagull.nx1.config.PublicConfig.VOICE_OBSERVATION_ENDPOINT).openConnection();
            connection.setConnectTimeout(3000);
            connection.setReadTimeout(3000);
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setRequestMethod("POST");
            connection.setDoOutput(true);
            connection.setFixedLengthStreamingMode(body.length);
            connection.setRequestProperty("Content-Type", "application/json");
            connection.setRequestProperty("Authorization", "Bearer " + token);
            try (OutputStream stream = connection.getOutputStream()) { stream.write(body); }
            if (connection.getResponseCode() != 202) Log.w("NX1Voice", "Observation not accepted");
        } catch (Exception e) {
            Log.w("NX1Voice", "Observation unavailable");
        } finally {
            if (connection != null) connection.disconnect();
        }
    }
}
