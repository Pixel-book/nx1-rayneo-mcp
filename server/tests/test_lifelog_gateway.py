"""Actual MCP dispatcher: authenticated raw-cache reads, bounded inputs, truthful coverage."""
import json, sys, unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent/'lifelog-gateway-1212'))
import gateway

class LifelogGatewayTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        directory=self.stack.enter_context(TemporaryDirectory())
        self.stack.enter_context(patch.dict('os.environ', {'NX1_LIFELOG_JOURNAL_ROOT':directory}))
        self.stack.enter_context(patch.object(gateway.workbench_bridge, 'available', return_value=False))
        def authorized(body, session=True):
            return 200, {'content-type':'application/json'}, json.dumps({'jsonrpc':'2.0','id':body['id'],
                'result':{'tools':[]} if body['method']=='tools/list' else {}}).encode()
        self.arc = self.stack.enter_context(patch.object(gateway, 'arc_forward', side_effect=authorized))
        self.fixture = {'state':'available','source':'official_active_lifelog_cache',
            'source_identity':'a'*64,'as_of_ms':1797086546036,'snapshot_id':'b'*64,
            'total':1,'count':1,'offset':0,'has_more':False,'next_offset':None,
            'segments':[{'segment_id':'c'*64,'task_id':'d'*64,'round_id':'fixture','role':'host',
                'text':'synthetic transcription','finished':True,'first_seen_ms':1797086546036,
                'updated_ms':1797086546036,'revision':'e'*64}],
            'coverage':{'complete_day':False,'retention_verified':False,'missing':['historical_archive_not_read']}}
        self.read = self.stack.enter_context(patch.object(gateway, 'read_records', return_value=self.fixture))
        self.client = gateway.app.test_client()
    def call(self, args):
        return self.client.post('/mcp', json={'jsonrpc':'2.0','id':'fixture','method':'tools/call',
            'params':{'name':'rayneo_lifelog_read','arguments':args}}, headers={'Authorization':'Bearer synthetic-only'})
    def test_current_cache_and_incremental_route(self):
        for args in ({}, {'date':'2026-12-12','after_updated_ms':1797086546036,'limit':1}):
            with self.subTest(args=args):
                r = self.call(args).json['result']
                self.assertFalse(r['isError'])
                answer=json.loads(r['content'][0]['text'])
                self.assertEqual(answer['segments'], self.fixture['segments'])
                self.assertEqual(answer['source'],'private_lifelog_journal')
                self.assertFalse(answer['coverage']['complete_day'])
                self.assertEqual(self.read.call_args.args[0],'/v1/lifelog')
                self.assertEqual(self.arc.call_args.args[0]['method'], 'ping')
    def test_revoked_auth_never_reads(self):
        self.arc.side_effect = None
        self.arc.return_value = (401, {'content-type':'application/json'}, b'{"error":"unauthorized"}')
        self.assertEqual(self.call({}).status_code, 401)
        self.read.assert_not_called()
    def test_invalid_arguments_never_read(self):
        for args in ({'limit':101},{'limit':True},{'offset':-1},{'after_updated_ms':-1},
                     {'date':'../private'},{'snapshot_id':'x'*64},{'url':'http://unrelated'}, {'limit':0}):
            with self.subTest(args=args): self.assertTrue(self.call(args).json['result']['isError'])
        self.read.assert_not_called()
    def test_snapshot_and_offline_errors_survive(self):
        for code, status in (('lifelog_snapshot_changed',409),('device_offline_or_timeout',503)):
            with self.subTest(code=code), patch.object(gateway,'read_records',side_effect=gateway.DeviceError(code,status)):
                r=self.call({}).json['result']
                self.assertTrue(r['isError'])
                self.assertEqual(json.loads(r['content'][0]['text'])['error'],code)
    def test_stored_text_survives_empty_cache_and_records_failure(self):
        first=json.loads(self.call({}).json['result']['content'][0]['text'])
        self.read.return_value={**self.fixture,'state':'empty','segments':[],'total':0,'count':0,'snapshot_id':'f'*64}
        empty=json.loads(self.call({}).json['result']['content'][0]['text'])
        self.assertEqual(empty['segments'],first['segments'])
        with patch.object(gateway,'read_records',side_effect=gateway.DeviceError('device_offline_or_timeout')):
            stale=json.loads(self.call({}).json['result']['content'][0]['text'])
        self.assertTrue(stale['stale']);self.assertFalse(stale['identity_current_verified'])
        self.assertEqual(stale['segments'],first['segments'])
    def test_readonly_catalog_no_new_unauthenticated_route(self):
        r=self.client.post('/mcp',json={'jsonrpc':'2.0','id':'fixture','method':'tools/list'}).json
        tool=next(t for t in r['result']['tools'] if t['name']=='rayneo_lifelog_read')
        self.assertTrue(tool['annotations']['readOnlyHint'])
        self.assertFalse(tool['inputSchema']['additionalProperties'])
        self.assertEqual(self.client.get('/v1/lifelog').status_code,404)
        self.read.assert_not_called()

if __name__=='__main__': unittest.main()
