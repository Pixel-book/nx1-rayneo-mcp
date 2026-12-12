package io.seagull.nx1.rayneobridge;

import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.Set;

/** Fixed diagnostics only; arbitrary SDK/model strings never become telemetry. */
final class ProbeFailureCodes {
    private static final Set<String> CODES = Collections.unmodifiableSet(new HashSet<>(Arrays.asList(
            "bridge_failure", "busy", "cancelled", "cleanup_unconfirmed", "create_failed", "deadline",
            "duplicate_json_key", "fingerprint_unavailable", "host_not_ready", "host_replaced",
            "incomplete_response", "init_failed", "invalid_asr", "invalid_callback", "invalid_deadline",
            "invalid_intent", "invalid_json", "invalid_json_constant", "invalid_model_encoding",
            "invalid_request_id", "invalid_source_span", "invalid_text", "model_config_unavailable",
            "model_output_too_large", "native_error", "overlapping_source_spans", "response_identity_changed",
            "response_identity_invalid", "response_limit", "server_config_unavailable", "start_failed",
            "start_rejected", "text_after_complete", "unexpected_intent", "unexpected_model_action",
            "unknown", "unknown_event", "worker_unavailable", "nlp_present", "tool_info_present",
            "event_tool_call", "event_client_action", "event_unspecified", "nlp_command_present")));
    private ProbeFailureCodes() { }
    static boolean isAllowed(String code) { return code != null && CODES.contains(code); }
    static String normalize(String code) { return isAllowed(code) ? code : "unknown"; }
}
