"""Verify device-scoped event telemetry with ephemeral credentials and synthetic markers."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

import gateway
import voice_observation_audit as voice


class VoiceObservationTest(unittest.TestCase):
    route = '/phone-school/voice-observation'
    sample = {'event': 'asr_final', 'turn': '0011223344556677', 'sequence': 0}

    def setUp(self):
        self.client = gateway.app.test_client()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.keyfile = Path(directory, 'device.sha256')
        self.token = secrets.token_urlsafe(32)
        self.keyfile.write_text(hashlib.sha256(self.token.encode()).hexdigest(), encoding='ascii')
        self.auth = {'Authorization': 'Bearer ' + self.token}
        self.enterContext(patch.object(gateway, 'PHONE_SCHOOL_HASH', self.keyfile))
        self.enterContext(patch.object(gateway, 'execute', side_effect=AssertionError('Unexpected business tool call')))

    def test_only_fixed_events_arrive_in_journal(self):
        for i, event in enumerate(('asr_final', 'nlp_seen', 'diagnostic_replaced', 'render_called',
                                   'response_complete', 'error', 'cancelled', 'module_ready',
                                   'hook_ready', 'hook_partial', 'hook_unavailable', 'asr_unmatched', 'nlp_unmatched',
                                   'wechat_hook_ready', 'wechat_hook_unavailable', 'wechat_claimed', 'wechat_completion_held',
                                   'wechat_result_ready', 'wechat_reply_returned', 'wechat_render_called', 'wechat_completed',
                                   'wechat_cancelled', 'wechat_deadline', 'wechat_late_dropped', 'wechat_failed',
                                   'semantic_hook_ready', 'semantic_hook_unavailable', 'semantic_claimed', 'semantic_result_ready',
                                   'semantic_reply_returned', 'semantic_render_called', 'semantic_cancelled', 'semantic_deadline',
                                   'semantic_late_dropped', 'semantic_failed', 'semantic_original_restored', 'semantic_asr_ready', 'semantic_model_ready', 'semantic_model_timeout', 'semantic_model_not_ready', 'semantic_model_rejected', 'semantic_model_start_failed', 'semantic_model_native_error', 'semantic_model_invalid_output', 'semantic_model_action_rejected', 'semantic_model_bridge_failure', 'semantic_model_incomplete', 'semantic_completion_held', 'semantic_completion_released', 'semantic_closed_without_nlp', 'semantic_executor_started',
                     'semantic_gate_entered', 'semantic_gate_partial', 'semantic_gate_duplicate', 'semantic_gate_sid', 'semantic_gate_looper', 'semantic_gate_input', 'semantic_gate_dialog', 'semantic_gate_link_auto', 'semantic_gate_link_ali', 'semantic_gate_link_rayneo', 'semantic_gate_link_rayclaw', 'semantic_gate_link_unknown', 'semantic_gate_inactive', 'semantic_gate_listener', 'semantic_gate_capacity', 'semantic_gate_accepted', 'semantic_gate_exception', 'semantic_native_asr_final', 'semantic_nlp_dialog_mismatch')):
            n = 1_000_000 if i == 6 else i
            with self.subTest(event=event), self.assertLogs(gateway.log) as logs:
                response = self.client.post(self.route, json=self.sample | {'event': event, 'sequence': n}, headers=self.auth)
            self.assertEqual((response.status_code, response.data), (202, b''))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual([log.getMessage() for log in logs.records],
                             [f'nx1 voice event={event} turn=0011223344556677 sequence={n}'])

    def test_unauthorized_and_revoked(self):
        with self.assertNoLogs(gateway.log):
            for headers in ({}, {'Authorization': 'Bearer bad'}, {'Authorization': 'Bearer invalid.oauth.jwt'}):
                response = self.client.post(self.route, json=self.sample, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertIn('Bearer', response.headers['WWW-Authenticate'])
            self.keyfile.unlink()
            self.assertEqual(self.client.post(self.route, json=self.sample, headers=self.auth).status_code, 401)

    def test_fixed_failure_reason_reaches_audit_without_payload(self):
        self.assertEqual(gateway.VOICE_FAILURE_CODES, voice.FAILURE_CODES)
        self.assertEqual(gateway.VOICE_FAILURE_EVENTS, voice.FAILURE_EVENTS)
        for event in sorted(gateway.VOICE_FAILURE_EVENTS):
            for failure in sorted(gateway.VOICE_FAILURE_CODES):
                payload = self.sample | {'event': event, 'failure_code': failure}
                with self.subTest(event=event, failure=failure), self.assertLogs(gateway.log) as logs:
                    response = self.client.post(self.route, json=payload, headers=self.auth)
                self.assertEqual(response.status_code, 202)
                rows = [{'MESSAGE': r.getMessage(), '__REALTIME_TIMESTAMP': '1800000000000000'} for r in logs.records]
                with patch.object(voice.time, 'time_ns', return_value=1_800_000_000_000_000_000), \
                     patch.object(voice, 'journal', side_effect=[[{}], [{}], rows]):
                    result = voice.audit(5)
                self.assertTrue(result['complete'])
                self.assertEqual(result['records'][0]['failure_code'], failure)
                self.assertEqual(set(result['records'][0]), {'turn', 'sequence', 'phase', 'time_utc', 'failure_code'})

    def test_failure_reason_rejects_unknown_text_and_mixed_diagnostics(self):
        sample = self.sample | {'event': 'semantic_probe_failed', 'failure_code': 'bridge_failure'}
        invalid = [{'failure_code': 'PRIVATE_MODEL_TEXT'}, {'failure_code': 'bridge_failure\n'},
                   {'failure_code': None}, {'failure_code': {}}, {'failure_code': False},
                   {'event': 'semantic_probe_passed'}, {'event': 'semantic_metadata_ready'},
                   {'native_code': 8001, 'error_stage': 'response'}, {'cloud_code': 'A'},
                   {'text': 'PRIVATE_MODEL_TEXT'}, {'error_stage': 'response'}]
        with self.assertNoLogs(gateway.log):
            for change in invalid:
                self.assertEqual(self.client.post(self.route, json=sample | change, headers=self.auth).status_code, 400)
            raw = '{"event":"semantic_probe_failed","turn":"0011223344556677","sequence":0,"failure_code":"bridge_failure","failure_code":"invalid_json"}'
            self.assertEqual(self.client.post(self.route, data=raw, content_type='application/json', headers=self.auth).status_code, 400)

    def test_reject_private_fields_and_unsupported_values_without_logging(self):
        invalid = [{'event': 'raw speech here'}, {'event': {}}, {'text': 'private transcript'},
                   {'turn': 'FEDCBA9876543210'}, {'turn': '00'}, {'turn': 0}, {'sequence': -1},
                   {'sequence': 1_000_001}, {'sequence': '1'}, {'sequence': 0.2}, {'sequence': False}]
        with self.assertNoLogs(gateway.log):
            for data in [self.sample | change for change in invalid] + [{}, [], {'event':'error'}]:
                response = self.client.post(self.route, json=data, headers=self.auth)
                self.assertEqual((response.status_code, response.json), (400, {'error': 'invalid_voice_observation'}))
            for raw in (b'{"event":"error","event":"asr_final","turn":"0011223344556677","sequence":7}',
                        b'{"event":"error","turn":"0011223344556677","seque\\u006ece":1,"sequence":2}', b'\xff', b'{'):
                self.assertEqual(self.client.post(self.route, data=raw, content_type='application/json',
                                                  headers=self.auth).status_code, 400)

    def test_reject_oversize_announced_and_streamed_bodies(self):
        class MustNotRead(BytesIO):
            def read(self, *args):
                raise AssertionError('Should reject the declared length first')
            def readinto(self, buffer):
                raise AssertionError('Should reject the declared length first')
        valid = json.dumps(self.sample).encode().ljust(256)
        self.assertEqual(self.client.post(self.route, data=valid, content_type='application/json',
                                          headers=self.auth).status_code, 202)
        with self.assertNoLogs(gateway.log):
            for env in ({'wsgi.input': MustNotRead(b''), 'CONTENT_LENGTH': '999999'},
                        {'wsgi.input': BytesIO(valid + b' '), 'CONTENT_LENGTH': '', 'wsgi.input_terminated': True}):
                response = self.client.post(self.route, environ_overrides=env, content_type='application/json', headers=self.auth)
                self.assertEqual(response.status_code, 400)

    def test_exact_path_origin_and_media(self):
        with self.assertNoLogs(gateway.log):
            for path, headers, code in ((self.route+'/', self.auth, 404), (self.route+'?x=1', self.auth, 400),
                                        (self.route, self.auth | {'Origin':'https://untrusted.test'}, 403)):
                response = self.client.post(path, json=self.sample, headers=headers)
                self.assertEqual(response.status_code, code)
                self.assertNotIn('Location', response.headers)
            for method in ('GET', 'PUT', 'DELETE', 'OPTIONS'):
                self.assertEqual(self.client.open(self.route, method=method, headers=self.auth).status_code, 405)
            self.assertEqual(self.client.post(self.route, data=json.dumps(self.sample), content_type='text/plain',
                                              headers=self.auth).status_code, 400)

    def test_seven_probe_phases_keep_legacy_shape(self):
        for suffix in ('started', 'passed', 'native_error', 'failed', 'timeout', 'not_ready', 'skipped'):
            event = 'semantic_probe_' + suffix
            with self.subTest(event=event), self.assertLogs(gateway.log) as logs:
                response = self.client.post(self.route, json=self.sample | {'event': event}, headers=self.auth)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(logs.records[0].getMessage(), f'nx1 voice event={event} turn=0011223344556677 sequence=0')

    def test_metadata_ready_does_not_carry_model_or_account_values(self):
        for event in ('semantic_metadata_ready', 'semantic_metadata_hook_ready', 'semantic_metadata_hook_unavailable'):
            data = self.sample | {'event': event}
            with self.assertLogs(gateway.log) as logs:
                reply = self.client.post(self.route, json=data, headers=self.auth)
            self.assertEqual(reply.status_code, 202)
            self.assertIsNotNone(voice.LINE.fullmatch(logs.records[0].getMessage()))
            with self.assertNoLogs(gateway.log):
                for extra in ({'model': 'MODEL_ID'}, {'userName': 'USER'}, {'deviceModel': 'DEVICE'},
                              {'native_code': 1009, 'error_stage': 'response'}):
                    self.assertEqual(self.client.post(self.route, json=data | extra, headers=self.auth).status_code, 400)

    def test_diagnostics_flask_to_audit_roundtrip(self):
        cases = [self.sample | {'event': event, 'native_code': code, 'error_stage': 'response', 'cloud_code': 'AUTH.TOKEN:expired_1-2'}
                 for event in sorted(gateway.VOICE_DIAGNOSTIC_EVENTS) for code in (8001, 1009)]
        cases += [self.sample | {'event': 'semantic_model_native_error', 'native_code': code, 'error_stage': stage}
                  for code, stage in ((-2_147_483_648, 'init'), (-1, 'start'), (0, 'response'), (2_147_483_647, 'response'))]
        cases += [self.sample | {'event': 'semantic_model_action_rejected', 'sequence': 1_000_000,
                                'native_code': 8001, 'error_stage': 'response', 'cloud_code': 'A' * 64}]
        for data in cases:
            with self.subTest(data=data), self.assertLogs(gateway.log) as logs:
                wire = json.dumps(data, separators=(',', ':')).encode()
                self.assertLessEqual(len(wire), 256)
                response = self.client.post(self.route, data=wire, content_type='application/json', headers=self.auth)
            self.assertEqual((response.status_code, response.data), (202, b''))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            expected = (f"nx1 voice event={data['event']} turn={data['turn']} sequence={data['sequence']}"
                        f" native_code={data['native_code']} error_stage={data['error_stage']}")
            if 'cloud_code' in data:
                expected += ' cloud_code=' + data['cloud_code']
            self.assertEqual([r.getMessage() for r in logs.records], [expected])
            row = {'MESSAGE': expected, '__REALTIME_TIMESTAMP': '1800000000000000'}
            with patch.object(voice.time, 'time_ns', return_value=1_800_000_000_000_000_000), \
                 patch.object(voice, 'journal', side_effect=[[{}], [{}], [row]]):
                audited = voice.audit(5)
            self.assertTrue(audited['complete'])
            record = audited['records'][0]
            self.assertEqual(record['phase'], data['event'])
            self.assertEqual({k: v for k, v in record.items() if k not in ('phase', 'time_utc')},
                             {k: v for k, v in data.items() if k != 'event'})

    def test_diagnostic_fields_are_strict_and_never_log_rejected_values(self):
        valid = self.sample | {'event': 'semantic_model_native_error', 'native_code': 8001, 'error_stage': 'response'}
        changes = [{'native_code': code} for code in (-2_147_483_649, 2_147_483_648, True, False, None, 8001.0, '8001', [], {})]
        changes += [{'error_stage': stage} for stage in ('', 'create', 'awaiting', 'response\n', 'response\x00', None, 0, [], {})]
        changes += [{'cloud_code': code} for code in ('', 'A' * 65, 'a b', 'https://private', 'Bearer=secret', '中文',
                                                     'A\n', 'A\r', 'A\x00', 'A\x7f', None, 1, False, [], {})]
        changes += [{'event': event} for event in ('asr_final', 'semantic_model_ready', 'semantic_result_ready',
                                                  'semantic_probe_started', 'semantic_probe_passed', 'semantic_probe_unknown')]
        changes += [{'native_code': 1000, 'cloud_code': '401'}, {'native_code': -1, 'cloud_code': 'AUTH'},
                    {'message': 'PRIVATE_ERROR_BODY'}, {'errorMessage': 'PRIVATE_ERROR_BODY'},
                    {'raw': 'PRIVATE_ERROR_BODY'}, {'token': 'PRIVATE_ERROR_BODY'}]
        cases = [valid | change for change in changes]
        cases += [{k: v for k, v in valid.items() if k != missing} for missing in ('native_code', 'error_stage')]
        cases += [self.sample | {'event': 'semantic_probe_failed', 'cloud_code': '401'}]
        with self.assertNoLogs(gateway.log):
            for data in cases:
                with self.subTest(data=data):
                    reply = self.client.post(self.route, json=data, headers=self.auth)
                    self.assertEqual((reply.status_code, reply.json), (400, {'error': 'invalid_voice_observation'}))
            raw = json.dumps(valid)[:-1] + ', "native_code":1009}'
            self.assertEqual(self.client.post(self.route, data=raw, content_type='application/json', headers=self.auth).status_code, 400)
            self.assertEqual(self.client.post(self.route, json=valid, headers={}).status_code, 401)


if __name__ == '__main__':
    unittest.main()
