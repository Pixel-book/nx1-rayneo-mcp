import json
import unittest
from unittest.mock import patch

import voice_observation_audit as voice


TURN = 'cafe0123456789ab'
NOW = 1_800_000_000_000_050


def row(phase='asr_final', seq=1, tick=1):
    return {'MESSAGE': f'[2026-12-06 21:15:00 +0800] [712] [INFO] nx1 voice event={phase} turn={TURN} sequence={seq}',
            '__REALTIME_TIMESTAMP': str(NOW - 8 + tick)}


class VoiceAuditTest(unittest.TestCase):
    def audit(self, rows, coverage=True):
        with patch.object(voice.time, 'time_ns', return_value=NOW * 1000), \
             patch.object(voice, 'journal', side_effect=[[{}], [{}] if coverage else [], rows]):
            return voice.audit(5)

    def test_empty_only_for_a_readable_complete_window(self):
        self.assertEqual(self.audit([])['state'], 'no_observed_events')
        self.assertEqual(self.audit([], coverage=False)['issues'], ['window_coverage_unconfirmed'])
        with patch.object(voice, 'journal', side_effect=voice.JournalError('journal_permission_denied')):
            self.assertEqual(voice.audit(5)['state'], 'journal_permission_denied')

    def test_strict_redacted_shape_and_time_order(self):
        r = self.audit([row('render_called', seq=2, tick=4), row()])
        self.assertTrue(r['complete'])
        self.assertEqual([item['phase'] for item in r['records']], ['asr_final', 'render_called'])
        self.assertEqual(set(r['records'][0]), {'turn', 'sequence', 'phase', 'time_utc'})
        for invalid in (row('raw-transcript'), row(seq=1_000_001), row(seq='01'),
                        {'MESSAGE': row()['MESSAGE'] + ' private-text', '__REALTIME_TIMESTAMP':str(NOW)}):
            denied = self.audit([invalid])
            self.assertFalse(denied['complete'])
            self.assertEqual((denied['records'], denied['issues']), ([], ['invalid_event']))
            self.assertNotIn('private-text', json.dumps(denied))

    def test_duplicates_and_sequence_regression(self):
        r = self.audit([row(seq=3), row(seq=2, tick=2), row(seq=2, tick=3)])
        self.assertEqual(r['issues'], ['duplicate_sequence', 'sequence_out_of_order'])
        self.assertFalse(r['complete'])
        cropped = self.audit([row()] * (voice.LIMIT + 1))
        self.assertIn('journal_truncated', cropped['issues'])
        self.assertEqual(len(cropped['records']), 256)
        for bad in (0, True, 1441):
            with self.assertRaises(ValueError):
                voice.audit(bad)

    def test_failure_reason_is_fixed_and_exclusive(self):
        for suffix in (' failure_code=PRIVATE_TEXT', ' failure_code=nlp_present extra=PRIVATE_TEXT',
                       ' native_code=1009 error_stage=response failure_code=nlp_present',
                       ' failure_code=nlp_present failure_code=tool_info_present'):
            item = row('semantic_probe_failed')
            item['MESSAGE'] += suffix
            result = self.audit([item])
            self.assertFalse(result['complete'])
            self.assertEqual(result['records'], [])
            self.assertNotIn('PRIVATE_TEXT', json.dumps(result))
        item = row('semantic_probe_passed')
        item['MESSAGE'] += ' failure_code=bridge_failure'
        self.assertEqual(self.audit([item])['issues'], ['invalid_event'])

    def test_startup_events_do_not_claim_voice_or_lens(self):
        for phase in ('module_ready', 'hook_ready', 'hook_partial', 'hook_unavailable', 'asr_unmatched', 'nlp_unmatched', 'semantic_metadata_ready', 'semantic_metadata_hook_ready', 'semantic_metadata_hook_unavailable'):
            result = self.audit([row(phase, seq=0)])
            self.assertTrue(result['complete'])
            self.assertEqual([v['phase'] for v in result['records']], [phase])
            self.assertNotIn('render_called', json.dumps(result))

    def test_wechat_phases_keep_listener_and_transport_distinct(self):
        phases = ('wechat_hook_ready', 'wechat_hook_unavailable', 'wechat_claimed', 'wechat_completion_held',
                  'wechat_result_ready', 'wechat_reply_returned', 'wechat_render_called', 'wechat_completed',
                  'wechat_cancelled', 'wechat_deadline', 'wechat_late_dropped', 'wechat_failed')
        result = self.audit([row(phase, seq=i, tick=i-len(phases)) for i, phase in enumerate(phases)])
        self.assertTrue(result['complete'])
        self.assertEqual([v['phase'] for v in result['records']], list(phases))
        self.assertNotIn('lens_delivered', json.dumps(result))

    def test_semantic_phases_are_metadata_only(self):
        phases = ('semantic_hook_ready', 'semantic_hook_unavailable', 'semantic_claimed', 'semantic_result_ready',
                  'semantic_reply_returned', 'semantic_render_called', 'semantic_cancelled', 'semantic_deadline',
                  'semantic_late_dropped', 'semantic_failed', 'semantic_original_restored', 'semantic_asr_ready', 'semantic_model_ready', 'semantic_model_timeout', 'semantic_model_not_ready', 'semantic_model_rejected', 'semantic_model_start_failed', 'semantic_model_native_error', 'semantic_model_invalid_output', 'semantic_model_action_rejected', 'semantic_model_bridge_failure', 'semantic_model_incomplete', 'semantic_completion_held', 'semantic_completion_released', 'semantic_closed_without_nlp', 'semantic_executor_started',
                     'semantic_gate_entered', 'semantic_gate_partial', 'semantic_gate_duplicate', 'semantic_gate_sid', 'semantic_gate_looper', 'semantic_gate_input', 'semantic_gate_dialog', 'semantic_gate_link_auto', 'semantic_gate_link_ali', 'semantic_gate_link_rayneo', 'semantic_gate_link_rayclaw', 'semantic_gate_link_unknown', 'semantic_gate_inactive', 'semantic_gate_listener', 'semantic_gate_capacity', 'semantic_gate_accepted', 'semantic_gate_exception', 'semantic_native_asr_final', 'semantic_nlp_dialog_mismatch')
        result = self.audit([row(phase, seq=i, tick=i-len(phases)) for i, phase in enumerate(phases)])
        self.assertTrue(result['complete'])
        self.assertEqual([v['phase'] for v in result['records']], list(phases))
        for value in result['records']:
            self.assertEqual(set(value), {'turn', 'sequence', 'phase', 'time_utc'})

    def test_probe_phases_and_optional_diagnostic_roundtrip(self):
        phases = ['semantic_probe_' + suffix for suffix in ('started', 'passed', 'native_error', 'failed', 'timeout', 'not_ready', 'skipped')]
        self.assertEqual([r['phase'] for r in self.audit([row(p, seq=i) for i, p in enumerate(phases)])['records']], phases)
        for phase in sorted(voice.DIAGNOSTIC_EVENTS):
            item = row(phase)
            item['MESSAGE'] += ' native_code=8001 error_stage=response cloud_code=AUTH.EXPIRED:1-2_3'
            result = self.audit([item])
            self.assertTrue(result['complete'])
            self.assertEqual({k: result['records'][0][k] for k in ('native_code', 'error_stage', 'cloud_code')},
                             {'native_code': 8001, 'error_stage': 'response', 'cloud_code': 'AUTH.EXPIRED:1-2_3'})
        for code in (-2_147_483_648, -1, 0, 2_147_483_647):
            item = row('semantic_model_native_error')
            item['MESSAGE'] += f' native_code={code} error_stage=init'
            result = self.audit([item])
            self.assertTrue(result['complete'])
            self.assertEqual(result['records'][0]['native_code'], code)
            self.assertNotIn('cloud_code', result['records'][0])

    def test_reject_malformed_diagnostics_without_exposing_suffix(self):
        suffixes = [' native_code=8001', ' error_stage=response', ' cloud_code=401',
                    ' error_stage=response native_code=8001', ' native_code=true error_stage=response',
                    ' native_code=8001.0 error_stage=response', ' native_code=+8001 error_stage=response',
                    ' native_code=08001 error_stage=response', ' native_code=-0 error_stage=response',
                    ' native_code=-2147483649 error_stage=response', ' native_code=2147483648 error_stage=response',
                    ' native_code=8001 error_stage=create', ' native_code=8001 error_stage=response cloud_code=',
                    ' native_code=1000 error_stage=response cloud_code=401',
                    ' native_code=8001 error_stage=response cloud_code=' + 'A' * 65,
                    ' native_code=8001 error_stage=response cloud_code=中文',
                    ' native_code=8001 error_stage=response cloud_code=https://private',
                    ' native_code=8001 error_stage=response cloud_code=A\n',
                    ' native_code=8001 error_stage=response cloud_code=A\x00',
                    ' native_code=8001 error_stage=response cloud_code=A\x7f',
                    ' native_code=8001 error_stage=response message=PRIVATE_ERROR_BODY',
                    ' native_code=8001 error_stage=response native_code=8001',
                    ' native_code=8001 error_stage=response cloud_code=A cloud_code=B']
        invalid = []
        for suffix in suffixes:
            item = row('semantic_model_native_error')
            item['MESSAGE'] += suffix
            invalid.append(item)
        for phase in ('asr_final', 'semantic_model_ready', 'semantic_result_ready', 'semantic_probe_started', 'semantic_probe_passed', 'semantic_probe_unknown'):
            item = row(phase)
            item['MESSAGE'] += ' native_code=8001 error_stage=response'
            invalid.append(item)
        for item in invalid:
            with self.subTest(message=item['MESSAGE']):
                result = self.audit([item])
                self.assertEqual((result['records'], result['issues']), ([], ['invalid_event']))
                self.assertNotIn('PRIVATE_ERROR_BODY', json.dumps(result))

    def test_equal_time_duplicate_diagnostics_do_not_compare_dicts(self):
        first, second = row('semantic_model_native_error'), row('semantic_model_native_error')
        first['MESSAGE'] += ' native_code=8001 error_stage=response cloud_code=FIRST'
        second['MESSAGE'] += ' native_code=1009 error_stage=start'
        result = self.audit([first, second])
        self.assertEqual(result['issues'], ['duplicate_sequence'])
        self.assertEqual([r['native_code'] for r in result['records']], [8001, 1009])


if __name__ == '__main__':
    unittest.main()
