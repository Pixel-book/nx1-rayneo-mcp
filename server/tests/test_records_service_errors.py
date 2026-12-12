"""Check MCP error semantics with a synthetic ARC and a local record-service listener."""

from contextlib import contextmanager, ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / 'nx1-tunnel').is_dir() else HERE.parent
sys.path.insert(0, str(ROOT))
import gateway


class SyntheticRecords(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get('Authorization') != 'Bearer fixture-key' or self.path != '/v1/records':
            self.send_error(400)
            return
        raw = b'{"total":0,"records":[]}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_):
        pass


class BrokenHTTP(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/broken-chunk':
            self.send_response(200)
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            self.wfile.write(b'not-a-chunk\r\n')
        # Otherwise close without sending any HTTP headers.

    do_POST = do_DELETE = do_GET

    def log_message(self, *_):
        pass


@contextmanager
def broken_listener():
    with ThreadingHTTPServer(('127.0.0.1', 0), BrokenHTTP) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


class RecordsErrorTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(gateway.workbench_bridge, 'available', return_value=False))
        stack.enter_context(patch.object(gateway, 'read_token', return_value='fixture-key'))
        self.real_arc_forward = gateway.arc_forward
        self.arc = stack.enter_context(patch.object(gateway, 'arc_forward', return_value=(
            200, {'Content-Type': 'application/json'}, b'{"id":"nx1-auth-check","result":{}}')))
        self.client = gateway.app.test_client()
        directory = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(directory) / 'receipts.sqlite')}))

    def call(self, name='rayneo_recordings_list', args=None):
        return self.client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                              'params': {'name': name, 'arguments': args or {}}})

    def tool_value(self, response, *, error):
        self.assertEqual(response.status_code, 200)
        result = response.json['result']
        self.assertIs(result['isError'], error)
        return json.loads(result['content'][0]['text'])

    def test_record_process_unreachable_and_restored_between_two_calls(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), SyntheticRecords, bind_and_activate=False) as server:
            server.server_bind()  # Reserve an actual loopback port without a listening process.
            with patch.object(gateway, 'RECORDS_PORT', server.server_port):
                value = self.tool_value(self.call(), error=True)
                self.assertEqual(value, {'error': 'records_service_unreachable_or_timeout',
                                         'component': 'records_service', 'arc_session_verified': True})
                self.assertNotIn('online', value)
                server.server_activate()
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    self.assertEqual(self.tool_value(self.call(), error=False), {'total': 0, 'records': []})
                finally:
                    server.shutdown()
                    thread.join()
        self.assertEqual(self.arc.call_count, 2)  # Only the normal authorization probe for each request.

    def test_storage_and_other_private_503_are_not_reported_as_an_offline_device(self):
        for upstream, expected in ((b'{"error":"storage_unavailable"}', 'storage_unavailable'),
                                   (b'{"error":"private path or title"}', 'records_service_unavailable'),
                                   (b'invalid response', 'records_service_unavailable')):
            with self.subTest(expected=expected), patch.object(gateway, 'fetch', return_value=(503, {}, upstream)):
                value = self.tool_value(self.call(), error=True)
                self.assertEqual(value, {'error': expected, 'component': 'records_service', 'arc_session_verified': True})
        with patch.object(gateway, 'fetch', return_value=(503, {}, b'{"error":"rayneo_profile_unavailable"}')):
            self.assertEqual(self.tool_value(self.call(), error=True)['error'], 'rayneo_profile_unavailable')

    def test_arc_auth_failure_never_touches_records_or_claims_verified_session(self):
        with patch.object(gateway, 'fetch') as records:
            self.arc.return_value = (401, {'Content-Type': 'application/json'}, b'{"error":"unauthorized"}')
            response = self.call()
            self.assertEqual((response.status_code, response.json), (401, {'error': 'unauthorized'}))
            records.assert_not_called()

    def test_transport_drops_during_arc_auth_or_delete_and_during_audio_open(self):
        audio = '/audio/' + 'a' * 32 + '.opus'
        with broken_listener() as port, patch.object(gateway, 'ARC_PORT', port):
            with patch.object(gateway, 'arc_forward', self.real_arc_forward):
                response = self.call()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['id'], 1)
                self.assertEqual(response.json['error']['message'], 'device_unreachable_or_timeout')
                self.assertEqual(response.json['error']['data']['authorization_status'], 'unverified')
                for response in (self.client.delete('/mcp'), self.client.get(audio)):
                    self.assertEqual((response.status_code, response.json), (503, {'error': 'device_offline'}))
            self.arc.return_value = (200, {'Mcp-Session-Id': 'fixture'}, b'{"id":"export-auth","result":{}}')
            self.assertEqual(self.client.get(audio).json, {'error': 'device_offline'})  # ARC export-session DELETE
        self.arc.return_value = (200, {}, b'{"id":"export-auth","result":{}}')
        with broken_listener() as port, patch.object(gateway, 'RECORDS_PORT', port):
            response = self.client.get(audio)
            self.assertEqual((response.status_code, response.json), (503, {'error': 'device_offline_or_timeout'}))

    def test_body_transport_errors_remain_port_specific_after_headers_arrive(self):
        with broken_listener() as port:
            for component, expected in (('ARC_PORT', 'device_offline'), ('RECORDS_PORT', 'device_offline_or_timeout')):
                with self.subTest(component=component), patch.object(gateway, component, port):
                    with self.assertRaises(gateway.DeviceError) as caught:
                        gateway.fetch(port, 'GET', '/broken-chunk')
                    self.assertEqual((caught.exception.status, str(caught.exception)), (503, expected))

    def test_ambiguous_write_receipt_and_replay_keep_old_error_code(self):
        args = {'request_id': 'fixture-id-001', 'title': 'fixture', 'body': 'fixture'}
        with patch.object(gateway, 'fetch', side_effect=gateway.DeviceError('device_offline_or_timeout')) as records:
            first = self.tool_value(self.call('rayneo_teleprompter_import', args), error=True)
            self.assertEqual(first, {'error': 'device_offline_or_timeout', 'state': 'unconfirmed', 'retryable': False})
            self.assertEqual(self.tool_value(self.call('rayneo_teleprompter_import', args), error=True), first)
            self.assertEqual([call.args[1] for call in records.call_args_list], ['POST', 'GET'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
