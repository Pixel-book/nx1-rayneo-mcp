"""List device-reported phases. Silence does not establish what the microphone heard.

render_called/wechat_render_called mark method entry, not delivery to the lens.
wechat_reply_returned only records the original NLP listener returning.
"""
import argparse
import json
import re
import time

from school_query_audit import JournalError, LIMIT, boundary, journal, timestamp


TAG = 'nx1 voice event='
DIAGNOSTIC_EVENTS = frozenset(
    'semantic_model_' + name for name in ('timeout', 'not_ready', 'rejected', 'start_failed', 'native_error',
                                         'invalid_output', 'action_rejected', 'bridge_failure', 'incomplete')
) | frozenset('semantic_probe_' + name for name in ('native_error', 'failed', 'timeout', 'not_ready', 'skipped'))
FAILURE_EVENTS = frozenset(('semantic_probe_failed', 'semantic_model_action_rejected'))
FAILURE_CODES = frozenset(('bridge_failure busy cancelled cleanup_unconfirmed create_failed deadline '
    'duplicate_json_key fingerprint_unavailable host_not_ready host_replaced incomplete_response init_failed '
    'invalid_asr invalid_callback invalid_deadline invalid_intent invalid_json invalid_json_constant '
    'invalid_model_encoding invalid_request_id invalid_source_span invalid_text model_config_unavailable '
    'model_output_too_large native_error overlapping_source_spans response_identity_changed response_identity_invalid '
    'response_limit server_config_unavailable start_failed start_rejected text_after_complete unexpected_intent '
    'unexpected_model_action unknown unknown_event worker_unavailable nlp_present tool_info_present '
    'event_tool_call event_client_action event_unspecified nlp_command_present').split())
LINE = re.compile(r'(?:\[[0-9 :+T.,-]+\] \[\d+\] \[INFO\] )?' + TAG
                  + r'(asr_final|nlp_seen|diagnostic_replaced|render_called|response_complete|error|cancelled|module_ready|hook_ready|hook_partial|hook_unavailable|asr_unmatched|nlp_unmatched|'
                    r'wechat_hook_ready|wechat_hook_unavailable|wechat_claimed|wechat_completion_held|wechat_result_ready|wechat_reply_returned|wechat_render_called|wechat_completed|wechat_cancelled|wechat_deadline|wechat_late_dropped|wechat_failed|'
                    r'semantic_hook_ready|semantic_hook_unavailable|semantic_claimed|semantic_result_ready|semantic_reply_returned|semantic_render_called|semantic_cancelled|semantic_deadline|semantic_late_dropped|semantic_failed|semantic_original_restored|semantic_asr_ready|semantic_model_ready|semantic_model_timeout|semantic_model_not_ready|semantic_model_rejected|semantic_model_start_failed|semantic_model_native_error|semantic_model_invalid_output|semantic_model_action_rejected|semantic_model_bridge_failure|semantic_model_incomplete|semantic_completion_held|semantic_completion_released|semantic_closed_without_nlp|semantic_executor_started|semantic_gate_entered|semantic_gate_partial|semantic_gate_duplicate|semantic_gate_sid|semantic_gate_looper|semantic_gate_input|semantic_gate_dialog|semantic_gate_link_auto|semantic_gate_link_ali|semantic_gate_link_rayneo|semantic_gate_link_rayclaw|semantic_gate_link_unknown|semantic_gate_inactive|semantic_gate_listener|semantic_gate_capacity|semantic_gate_accepted|semantic_gate_exception|semantic_native_asr_final|semantic_nlp_dialog_mismatch|'
                    r'semantic_metadata_ready|semantic_metadata_hook_ready|semantic_metadata_hook_unavailable|semantic_probe_started|semantic_probe_passed|semantic_probe_native_error|semantic_probe_failed|semantic_probe_timeout|semantic_probe_not_ready|semantic_probe_skipped)'
                    r' turn=([0-9a-f]{16}) sequence=(0|[1-9][0-9]{0,6})'
                    r'(?: native_code=(0|-?[1-9][0-9]{0,9}) error_stage=(init|start|response)'
                    r'(?: cloud_code=([A-Za-z0-9_.:-]{1,64}))?)?'
                    r'(?: failure_code=([a-z_]{1,40}))?')


def audit(minutes):
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError('minutes must be 1..1440')
    until = time.time_ns() // 1000
    since = until - minutes * 60_000_000
    report = {'since_utc': timestamp(since), 'until_utc': timestamp(until), 'complete': False}
    probe = ['--lines=1', '--output-fields=_SYSTEMD_UNIT']
    try:
        if not journal([*probe, '--until=' + boundary(until)]):
            raise JournalError('journal_missing')
        coverage = bool(journal([*probe, '--until=' + boundary(since)]))
        lines = journal(['--since=' + boundary(since), '--until=' + boundary(until),
                         '--lines=' + str(LIMIT + 1), '--output-fields=MESSAGE', '--case-sensitive=yes',
                         '--grep=(?:^| )nx1 voice event='], grep=True)
    except JournalError as exc:
        return dict(report, state=str(exc))
    events = []
    issues = set()
    if not coverage:
        issues.add('window_coverage_unconfirmed')
    if len(lines) > LIMIT:
        issues.add('journal_truncated')
    for row in lines:
        raw_time, message = row.get('__REALTIME_TIMESTAMP'), row.get('MESSAGE')
        matched = LINE.fullmatch(message) if isinstance(message, str) else None
        if not matched or not isinstance(raw_time, str) or not re.fullmatch('[0-9]{1,17}', raw_time):
            issues.add('invalid_event')
            continue
        phase, turn, raw_seq, raw_native, stage, cloud, failure = matched.groups()
        seq, tick = int(raw_seq), int(raw_time)
        if seq > 1_000_000 or not since <= tick <= until:
            issues.add('invalid_event')
            continue
        diagnostic = {}
        if failure is not None:
            if raw_native is not None or phase not in FAILURE_EVENTS or failure not in FAILURE_CODES:
                issues.add('invalid_event')
                continue
            diagnostic['failure_code'] = failure
        if raw_native is not None:
            native = int(raw_native)
            if (phase not in DIAGNOSTIC_EVENTS or not -2_147_483_648 <= native <= 2_147_483_647
                    or cloud is not None and native not in (8001, 1009)):
                issues.add('invalid_event')
                continue
            diagnostic = {'native_code': native, 'error_stage': stage}
            if cloud is not None:
                diagnostic['cloud_code'] = cloud
        events.append((tick, turn, seq, phase, diagnostic))
    seen = set()
    highest = {}
    records = []
    for tick, turn, seq, phase, diagnostic in sorted(events, key=lambda item: item[:4])[-LIMIT:]:
        if (turn, seq) in seen:
            issues.add('duplicate_sequence')
        elif turn in highest and seq < highest[turn]:
            issues.add('sequence_out_of_order')
        highest[turn] = max(highest.get(turn, seq), seq)
        seen.add((turn, seq))
        records.append({'turn': turn, 'sequence': seq, 'phase': phase, 'time_utc': timestamp(tick), **diagnostic})
    return dict(report, state='partial' if issues else 'matched' if records else 'no_observed_events',
                complete=not issues, issues=sorted(issues), records=records)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--minutes', required=True, type=int, metavar='1..1440')
    try:
        result = audit(parser.parse_args().minutes)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=True))
    raise SystemExit(0 if result['complete'] else 1)
