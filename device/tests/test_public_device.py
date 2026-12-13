# SPDX-License-Identifier: Apache-2.0
"""Exercise the public copies only, using generated credentials and synthetic content."""
import ast
import gzip
import http.client
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

DEVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEVICE))
import configure


class PublicDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.state = Path(cls.temp.name).resolve()
        configure.configure(cls.state, 'relay.example.invalid', 22)
        cls.env = patch.dict(os.environ, NX1_STATE_DIR=str(cls.state),
                             NX1_RECORDS_TOKEN_FILE=str(cls.state / 'records-token'))
        cls.env.start()
        import device_config
        importlib.reload(device_config)
        cls.records = importlib.import_module('records')

    @classmethod
    def tearDownClass(cls):
        cls.env.stop(); cls.temp.cleanup()

    def test_import_closure_without_server_or_device_access(self):
        modules = {p.stem for p in DEVICE.glob('*.py')}
        for path in DEVICE.glob('*.py'):
            tree = ast.parse(path.read_text('utf8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import): names = [n.name.split('.')[0] for n in node.names]
                elif isinstance(node, ast.ImportFrom): names = [(node.module or '').split('.')[0]]
                else: continue
                for name in names:
                    self.assertTrue(name in sys.stdlib_module_names or name in modules, (path.name, name))
        for name in ('records', 'official_android', 'plain_todo', 'nx1_display', 'nx1_arc',
                     'device_diagnostics', 'glasses_status', 'rayneo_todo_cache', 'rayneo_todo_feed',
                     'rayneo_lifelog', 'lifelog_mdbx', 'local_todo_sync'):
            module = importlib.import_module(name)
            self.assertEqual(Path(module.__file__).resolve().parent, DEVICE)

    def test_local_configuration_is_idempotent_without_printed_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            first = configure.configure(state, 'relay.example.invalid', 443)
            before = (state / 'records-token').read_bytes()
            second = configure.configure(state, 'relay.example.invalid', 443)
            self.assertEqual(first, second)
            self.assertEqual(before, (state / 'records-token').read_bytes())
            self.assertNotIn(before.decode().strip(), json.dumps(second))
            with self.assertRaises(ValueError): configure.configure(state, 'host;false', 22)
            with self.assertRaises(ValueError): configure.configure(state, 'other.example.invalid', 22)
            self.assertEqual(before, (state / 'records-token').read_bytes())

    def test_real_loopback_http_authentication_and_read_contract(self):
        import offline_lifelog as life
        import offline_captions as captions
        server = self.records.ThreadingHTTPServer(('127.0.0.1', 0), self.records.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            client.request('GET', '/v1/lifelog')
            response = client.getresponse(); self.assertEqual(response.status, 401); response.read()
            with patch.object(life, 'read_preserved_lifelog', return_value={'state':'empty','segments':[], 'coverage':{'complete_day':False}}):
                client.request('GET', '/v1/lifelog?limit=2', headers={'Authorization':'Bearer ' + self.records.KEY})
                response = client.getresponse(); self.assertEqual(response.status, 200)
                self.assertFalse(json.loads(response.read())['coverage']['complete_day'])
                client.request('GET', '/v1/lifelog?endpoint=http://example.invalid', headers={'Authorization':'Bearer ' + self.records.KEY})
                response = client.getresponse(); self.assertEqual(response.status, 400); response.read()
            for path in ('/v1/caption-preserved','/v1/caption-preserver','/v1/lifelog-preserver'):
                client.request('GET',path)
                response=client.getresponse();self.assertEqual(response.status,401);response.read()
            with patch.object(captions,'read_preserved_captions',return_value={
                    'state':'empty','view':'sessions','total':0,'sessions':[],
                    'coverage':{'complete':False,'gaps':[]}}) as reader:
                client.request('GET','/v1/caption-preserved?view=sessions&limit=2',headers={'Authorization':'Bearer '+self.records.KEY})
                response=client.getresponse();self.assertEqual(response.status,200)
                self.assertFalse(json.loads(response.read())['coverage']['complete'])
                reader.assert_called_once_with(view='sessions',limit=2)
                client.request('GET','/v1/caption-preserved?path=/arbitrary',headers={'Authorization':'Bearer '+self.records.KEY})
                response=client.getresponse();self.assertEqual(response.status,400);response.read()
            with patch.object(captions,'read_preserved_captions',side_effect=captions.CaptionError('caption_identity_unverified')):
                client.request('GET','/v1/caption-preserved',headers={'Authorization':'Bearer '+self.records.KEY})
                response=client.getresponse();self.assertEqual(response.status,503)
                self.assertEqual(json.loads(response.read())['error'],'caption_identity_unverified')
            client.close()
        finally:
            server.shutdown(); server.server_close(); thread.join(3)

    def test_captions_three_hours_paging_revision_and_true_coverage(self):
        now = time.time_ns() // 1000000
        start = now - 10800000
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder).resolve() / 'user_123'
            cache = profile / 'session_detail_cache/v1'; cache.mkdir(parents=True)
            intake = profile / 'session_realtime_intake/v1'; intake.mkdir(parents=True)
            path = intake / ('a'*40 + '.json.gz')
            rows = [{'startTimeMs':start+i*30000,'endTimeMs':start+i*30000+10000,
                     'sourceText':'synthetic caption '+str(i),'isFinal':True} for i in range(360)]
            document = {'sessionType':'caption','transcript':{'startedAtMs':start,'endedAtMs':None,
                         'revision':1,'utterances':rows}}
            path.write_bytes(gzip.compress(json.dumps(document).encode()))
            flags = {name:getattr(os,name,0) for name in ('O_NOFOLLOW','O_NONBLOCK')}
            with patch.multiple(os, create=True, **flags):
                page = self.records.live_captions(cache,10800,now,offset=0,limit=29)
                snapshot=page['snapshot_id']; seen=list(page['segments'])
                while page['next_offset'] is not None:
                    page=self.records.live_captions(cache,10800,now,offset=page['next_offset'],limit=29,snapshot_id=snapshot)
                    seen.extend(page['segments'])
                self.assertEqual(len(seen),360); self.assertEqual(len({x['start_ms'] for x in seen}),360)
                self.assertEqual(page['coverage'],'available_intake_only')
                self.assertTrue(page['partial'])  # This page excludes previously paged content.
                middle=self.records.live_captions(cache,10800,now,anchor_ms=start+60000,before_seconds=30,after_seconds=30,offset=0)
                self.assertEqual(len(middle['segments']),2)
                document['transcript']['revision']=2; rows[0]['sourceText']='synthetic correction'
                path.write_bytes(gzip.compress(json.dumps(document).encode()))
                with self.assertRaisesRegex(LookupError,'snapshot_changed'):
                    self.records.live_captions(cache,10800,now,offset=29,limit=29,snapshot_id=snapshot)
                with self.assertRaises(ValueError): self.records.live_captions(cache,10801,now)


if __name__ == '__main__':
    unittest.main()
