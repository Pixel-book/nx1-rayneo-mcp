"""Run the device-only MCP against synthetic timetable data and short-lived local credentials."""
import hashlib
import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
import secrets
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import gateway
import school_schedule
from werkzeug.serving import make_server


class PhoneSchoolTest(unittest.TestCase):
    def setUp(self):
        self.client = gateway.app.test_client()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.key_path = Path(directory) / 'phone-school-token.sha256'
        self.enterContext(patch.object(gateway, 'PHONE_SCHOOL_HASH', self.key_path))
        self.token = secrets.token_urlsafe(32)
        self.digest = hashlib.sha256(self.token.encode('ascii')).hexdigest()
        self.key_path.write_text(self.digest + '\n', encoding='ascii')
        self.auth = {'Authorization': 'Bearer ' + self.token}
        self.arc = self.enterContext(patch.object(gateway, 'arc_forward', side_effect=AssertionError('unexpected ARC relay')))

    def post(self, envelope, path='/phone-school/mcp', headers=None):
        return self.client.post(path, json=envelope, headers=self.auth if headers is None else headers)

    @staticmethod
    def rpc(method, params=None):
        message = {'jsonrpc': '2.0', 'method': method, 'id': 3}
        if params is not None:
            message['params'] = params
        return message

    def test_lifecycle_and_only_tool(self):
        init = self.post(self.rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                                 'clientInfo': {'name': 'qa', 'version': '1'}}))
        self.assertEqual(init.json['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(init.json['result']['capabilities'], {'tools': {}})
        self.assertNotIn('Mcp-Session-Id', init.headers)
        ack = self.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual((ack.status_code, ack.data), (202, b''))
        listing = self.post(self.rpc('tools/list'), headers=self.auth | {'MCP-Protocol-Version': '2025-06-18'})
        self.assertEqual(listing.json['result']['tools'], [gateway.SCHOOL_TOOL])
        self.assertTrue(listing.json['result']['tools'][0]['annotations']['readOnlyHint'])
        self.assertEqual(self.post(self.rpc('ping')).json['result'], {})
        self.assertEqual(listing.headers['Cache-Control'], 'no-store')

    def test_production_projection_and_correlated_receipt(self):
        upstream = [{'now_ms': 1900000000000, 'timezone': 'Asia/Shanghai'}, []]
        with patch.object(school_schedule.wb, 'workbench', side_effect=upstream) as backend, self.assertLogs(gateway.log) as logs:
            answer = self.post(self.rpc('tools/call', {'name': 'school_next_class', 'arguments': {}}))
        result = answer.json['result']
        self.assertFalse(result['isError'])
        value = json.loads(result['content'][0]['text'])
        self.assertFalse(value['coverage'])
        self.assertEqual(value['reason'], 'date_outside_registered_timetable')
        self.assertEqual(value['display_text'], school_schedule.assistant_answer(value))
        self.assertEqual([call.args[1]['action'] for call in backend.call_args_list],
                         ['get_classroom_plan', 'list_calendar_events'])
        receipt = value['query_receipt']
        self.assertRegex(receipt, '^[a-f0-9]{32}$')
        digest = hashlib.sha256((receipt + '\n' + value['display_text']).encode()).hexdigest()
        tag = f'nx1 tool=school_next_class receipt={receipt} origin=nx1_module'
        self.assertEqual([r.getMessage() for r in logs.records],
                         [f'{tag} phase=received', f'{tag} answer_sha256={digest} result=ok'])
        self.assertNotIn(self.token, str(logs.output))
        self.assertNotIn(value['display_text'], str(logs.output))

    def test_only_authenticated_tool_calls_audit_valid_entry_on_both_lines(self):
        query = self.rpc('tools/call', {'name': 'school_next_class'})
        for entry in ('admin_text', 'host_uri'):
            with self.subTest(entry=entry), patch.object(school_schedule, 'next_class', return_value={'display_text': 'test'}), \
                 self.assertLogs(gateway.log) as logs:
                response = self.post(query, headers=self.auth | {'X-NX1-School-Entry': entry})
                receipt = json.loads(response.json['result']['content'][0]['text'])['query_receipt']
                prefix = f'nx1 tool=school_next_class receipt={receipt} origin=nx1_module entry={entry} '
                digest = hashlib.sha256((receipt+'\ntest').encode()).hexdigest()
                self.assertEqual([r.getMessage() for r in logs.records],
                                 [prefix+'phase=received', prefix+f'answer_sha256={digest} result=ok'])
        with patch.object(gateway, 'execute') as execute, self.assertNoLogs(gateway.log, level='INFO'):
            for bad in ('', 'HOST_URI', 'unreported', 'host_uri, admin_text', 'voice'):
                denied = self.post(query, headers=self.auth | {'X-NX1-School-Entry': bad})
                self.assertEqual((denied.status_code, denied.json), (400, {'error': 'invalid_school_entry'}))
            self.assertEqual(self.post(query, headers={'X-NX1-School-Entry': 'bad'}).status_code, 401)
            self.assertEqual(self.post(self.rpc('tools/list'), headers=self.auth | {'X-NX1-School-Entry':'bad'}).status_code, 200)
            execute.assert_not_called()

    def test_unauthorized_and_corrupt_key(self):
        for bearer in ('', 'Basic ' + self.token, 'Bearer ' + self.token + '=', 'Bearer ' + self.token[:-1],
                       'Bearer AAA.BBB.' + self.token, 'Bearer ' + secrets.token_urlsafe(32)):
            with self.subTest(shape=len(bearer)):
                denied = self.post(self.rpc('tools/list'), headers={'Authorization': bearer} if bearer else {})
                self.assertEqual(denied.status_code, 401)
                self.assertIn('Bearer', denied.headers['WWW-Authenticate'])
                self.assertNotIn('Location', denied.headers)
        for bad in (b'', b'F' * 64, self.digest.encode() + b'\nextra', b'\xff' * 64, b' ' + self.digest.encode()):
            self.key_path.write_bytes(bad)
            self.assertEqual(self.post(self.rpc('ping')).status_code, 401)

    def test_rotation_and_revocation_take_effect_immediately(self):
        ping = self.rpc('ping')
        self.assertEqual(self.post(ping).status_code, 200)
        rotated = secrets.token_urlsafe(32)
        new_headers = {'Authorization': 'bearer ' + rotated}
        self.key_path.write_bytes(hashlib.sha256(rotated.encode()).hexdigest().encode())
        self.assertEqual(self.post(ping).status_code, 401)
        self.assertEqual(self.post(ping, headers=new_headers).status_code, 200)
        self.key_path.unlink()
        self.assertEqual(self.post(ping, headers=new_headers).status_code, 401)

    @unittest.skipUnless(find_spec('mcp'), 'MCP Python SDK is optional')
    def test_sdk_streamable_http_loopback(self):
        from mcp import ClientSession, types
        from mcp.client.streamable_http import streamable_http_client
        if 'protocol_version' in types.InitializeResult.model_fields:
            import httpx2 as httpx
        else:
            import httpx

        server = make_server('127.0.0.1', 0, gateway.app, threaded=True)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        async def query():
            url = f'http://127.0.0.1:{server.server_port}/phone-school/mcp'
            async with httpx.AsyncClient(headers=self.auth, trust_env=False, timeout=5) as http:
                async with streamable_http_client(url, http_client=http) as streams:
                    # SDK 1.x also supplies a session-id getter. 2.x returns just the streams.
                    self.assertIn(len(streams), (2, 3))
                    read, write = streams[:2]
                    async with ClientSession(read, write) as session:
                        info = await session.initialize()
                        self.assertEqual(info.model_dump(by_alias=True)['protocolVersion'], gateway.PHONE_MCP_VERSION)
                        if len(streams) == 3:
                            self.assertIsNone(streams[2]())
                        await session.send_ping()
                        self.assertEqual([tool.name for tool in (await session.list_tools()).tools], ['school_next_class'])
                        result = await session.call_tool('school_next_class', {})
                        self.assertFalse(result.model_dump(by_alias=True)['isError'])
                        self.assertRegex(json.loads(result.content[0].text)['query_receipt'], '^[a-f0-9]{32}$')

        try:
            with patch.object(school_schedule.wb, 'workbench', side_effect=OSError('synthetic offline')):
                asyncio.run(asyncio.wait_for(query(), timeout=15))
        finally:
            server.shutdown()
            worker.join(3)
            server.server_close()

    def test_cannot_select_another_resource_or_smuggle_arguments(self):
        with patch.object(gateway, 'execute', side_effect=AssertionError('unexpected tool execution')):
            for name in ('nx1_status', 'android_list_apps', 'school_bell_settings', 'workbench_calendar_list', ''):
                denied = self.post(self.rpc('tools/call', {'name': name, 'arguments': {}}))
                self.assertEqual(denied.json['error']['message'], 'tool_not_allowed')
            for params in ({'name': 'school_next_class', 'arguments': value} for value in
                           ({'url': 'https://invalid.example/'}, {'date': 1}, None, [], '')):
                self.assertEqual(self.post(self.rpc('tools/call', params)).json['error']['code'], -32602)
            for method, params in (('tools/call', {'name': 'school_next_class', 'origin': 'client'}),
                                   ('tools/list', {'cursor': 'arbitrary'}), ('resources/read', {'uri': 'x'})):
                self.assertIn('error', self.post(self.rpc(method, params)).json)

    def test_transport_rejects_unsupported_requests_without_redirect(self):
        ping = self.rpc('ping')
        for path, status in (('/phone-school/mcp/', 404), ('/phone-school/mcp?access_token=x', 400),
                             ('/phone-school/other', 404)):
            response = self.post(ping, path=path)
            self.assertEqual(response.status_code, status)
            self.assertNotIn('Location', response.headers)
        for method in ('GET', 'PUT', 'DELETE', 'OPTIONS'):
            self.assertEqual(self.client.open('/phone-school/mcp', method=method, headers=self.auth).status_code, 405)
        self.assertEqual(self.post(ping, headers=self.auth | {'Origin': 'https://untrusted.test'}).status_code, 403)
        self.assertEqual(self.post(ping, headers=self.auth | {'MCP-Protocol-Version': 'wrong'}).status_code, 400)
        for invalid in ([ping], ping | {'id': True}, ping | {'id': None}, {'jsonrpc': '2.0', 'method': 'tools/call'}):
            self.assertEqual(self.post(invalid).status_code, 400)

    def test_public_route_uses_only_existing_arc_authentication(self):
        self.arc.side_effect = None
        self.arc.return_value = (401, {'Content-Type': 'application/json'}, b'{"error":"unauthorized"}')
        for method, args in (('tools/list', {}), ('tools/call', {'name': 'school_next_class'})):
            with patch.object(gateway, 'phone_school_authorized', side_effect=AssertionError('device auth on public route')), \
                 patch.object(gateway, 'execute', side_effect=AssertionError('unauthorized execution')):
                self.assertEqual(self.post(self.rpc(method, args), path='/mcp').status_code, 401)
        self.assertEqual([c.args[0]['method'] for c in self.arc.call_args_list], ['tools/list', 'ping'])
        self.arc.return_value = (200, {'Content-Type': 'application/json'}, b'{"jsonrpc":"2.0","id":"nx1-auth-check","result":{}}')
        with patch.object(gateway.workbench_bridge, 'available', return_value=True), \
             patch.object(school_schedule, 'next_class', return_value={'display_text': 'sample'}), self.assertLogs(gateway.log) as logs:
            public = self.post(self.rpc('tools/call', {'name': 'school_next_class'}), path='/mcp',
                               headers={'Authorization': 'Bearer synthetic.oauth.jwt', 'X-Origin': 'nx1_module',
                                        'X-NX1-School-Entry': 'host_uri'})
        self.assertFalse(public.json['result']['isError'])
        self.assertNotIn('origin=', str(logs.output))
        self.assertNotIn('entry=', str(logs.output))
        self.assertTrue(logs.records[0].getMessage().endswith(' phase=received'))
        self.assertTrue(logs.records[1].getMessage().endswith(' result=ok'))


if __name__ == '__main__':
    unittest.main()
