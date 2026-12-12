"""Actual Flask authorization/dispatch and actual SQLite issue records; synthetic content only."""
from contextlib import ExitStack
import importlib.util,json,os,sys,time,unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import diagnostic_collect as collector
import gateway,gateway_issues
from issue_store import IncidentStore

class GatewayIssueTest(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.directory=Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ,{'NX1_ISSUES_DB':str(self.directory/'private/issues.sqlite3'),
            'NX1_DIAGNOSTIC_ROOT':str(self.directory/'collector')}))
        self.stack.enter_context(patch.object(gateway.workbench_bridge,'available',return_value=False))
        def auth(body,session=True):
            return 200,{'content-type':'application/json'},json.dumps({'jsonrpc':'2.0','id':body['id'],
                'result':{'tools':[]} if body['method']=='tools/list' else {}}).encode()
        self.auth=self.stack.enter_context(patch.object(gateway,'arc_forward',side_effect=auth))
        self.client=gateway.app.test_client()
        self.addCleanup(gateway_issues._queue.join)
    def call(self,name,args):
        r=self.client.post('/mcp',json={'jsonrpc':'2.0','id':'fixture','method':'tools/call',
            'params':{'name':name,'arguments':args}},headers={'Authorization':'Bearer synthetic-only'})
        return r
    def result(self,name,args):
        r=self.call(name,args).json['result'];return r['isError'],json.loads(r['content'][0]['text'])
    def report(self):
        error,receipt=self.result('nx1_issue_report',{'source':'captions','description':'本人反馈：字幕停了。原因尚未确认。',
            'request_id':'fixture-report-001'})
        self.assertFalse(error);return receipt
    def test_report_read_annotate_and_retry(self):
        first=self.report();self.assertEqual(first,self.report()|{'duplicate':False})
        error,row=self.result('nx1_issue_read',{'issue_id':first['id']});self.assertFalse(error)
        self.assertEqual(row['status'],'open');self.assertEqual(row['version'],2)
        args={'issue_id':row['id'],'expected_version':row['version'],'request_id':'fixture-note-001',
              'description':'设备证据：合成超时码。AI推断：需要进一步核对。'}
        error,note=self.result('nx1_issue_annotate',args);self.assertFalse(error)
        error,replay=self.result('nx1_issue_annotate',args);self.assertFalse(error);self.assertTrue(replay['duplicate'])
        self.assertEqual(note['version'],replay['version'])
        error,conflict=self.result('nx1_issue_annotate',{**args,'request_id':'fixture-note-002'})
        self.assertTrue(error);self.assertEqual(conflict['error'],'version_conflict')
    def test_index_and_metadata_hide_text(self):
        row=self.report()
        for name,args in [('nx1_issues_list',{'source':'captions'}),('nx1_issue_read',{'issue_id':row['id'],'detail':'metadata'})]:
            error,value=self.result(name,args);self.assertFalse(error)
            encoded=json.dumps(value,ensure_ascii=False);self.assertNotIn('本人反馈',encoded);self.assertNotIn('字幕停了',encoded)
    def test_issue_context_has_observation_time_not_claimed_incident_state(self):
        receipt=self.report();row=gateway_issues.store().read(receipt['id'])
        sampler=collector.DiagnosticCollector(os.environ['NX1_DIAGNOSTIC_ROOT'],store=gateway_issues.store())
        with sampler.db() as db:sampler.save_state(db,{'observed_at_ms':row['occurred_at_ms']+10,'battery_pct':50,'active_transport':'wifi','private':'not stored'})
        error,value=self.result('nx1_issue_read',{'issue_id':receipt['id']});self.assertFalse(error)
        context=value['device_context'];self.assertEqual(context['count'],1)
        self.assertEqual(context['samples'][0]['offset_ms'],10)
        self.assertEqual(context['meaning'],'nearby_observations_not_state_at_incident_time')
        self.assertNotIn('private',context['samples'][0])
    def test_revoked_auth_never_creates_issue(self):
        self.auth.side_effect=None;self.auth.return_value=(401,{'content-type':'application/json'},b'{"error":"unauthorized"}')
        r=self.call('nx1_issue_report',{'source':'captions','description':'fixture','request_id':'fixture-revoked-001'})
        self.assertEqual(r.status_code,401)
        self.assertEqual(gateway_issues.store().list()['total'],0)
    def test_tool_cannot_resolve_or_set_actor_authorization(self):
        row=self.report()
        args={'issue_id':row['id'],'expected_version':row['version'],'request_id':'fixture-note-001','description':'fixture'}
        for extra in ({'status':'resolved'},{'human_requested_status':True},{'keep':False}):
            error,_=self.result('nx1_issue_annotate',{**args,**extra});self.assertTrue(error)
        self.assertEqual(gateway_issues.store().read(row['id'])['status'],'open')
    def test_settings_pause_and_resume_without_device_changes(self):
        with patch.object(gateway,'read_records') as reader:
            for mode,wanted in [('off',False),('status',False),('on',True)]:
                error,result=self.result('nx1_diagnostics_settings',{'mode':mode})
                self.assertFalse(error);self.assertIs(result['enabled'],wanted)
            reader.assert_not_called()
    def test_settings_and_timer_use_same_configuration_and_store(self):
        with patch.dict(os.environ):
            os.environ.pop('NX1_ISSUES_DB',None)
            root=Path(os.environ['NX1_DIAGNOSTIC_ROOT'])
            timer=collector.DiagnosticCollector(root)
            self.result('nx1_diagnostics_settings',{'mode':'off'})
            self.assertFalse(timer.status()['enabled'])
            receipt=self.report()
            self.assertEqual(timer.store.read(receipt['id'])['version'],2)
            self.assertEqual(gateway_issues.store().path,timer.store.path)
    def test_business_error_is_recorded_without_arguments(self):
        with patch.object(gateway,'read_records',side_effect=gateway.DeviceError('device_offline_or_timeout')):
            error,value=self.result('rayneo_live_captions_read',{'seconds':60})
            self.assertTrue(error)
        gateway_issues._queue.join();rows=gateway_issues.store().list(source='captions')['items']
        self.assertEqual(len(rows),1);row=gateway_issues.store().read(rows[0]['id'])
        self.assertEqual(row['error_code'],'device_offline_or_timeout')
        self.assertNotIn('arguments',row);self.assertNotIn('Authorization',json.dumps(row))
    def test_normal_voice_events_do_not_create_issues(self):
        for event in ('semantic_claimed','semantic_model_ready','semantic_render_called'):
            self.assertFalse(gateway_issues.voice_observation({'event':event,'turn':'a'*16,'sequence':1}))
        self.assertTrue(gateway_issues.voice_observation({'event':'semantic_deadline','turn':'a'*16,'sequence':2}))
        gateway_issues._queue.join();self.assertEqual(gateway_issues.store().list()['total'],1)
    def test_storage_failure_does_not_change_business_result(self):
        with (patch.object(gateway_issues,'store',side_effect=RuntimeError('synthetic failure')),
              patch.object(gateway,'read_records',side_effect=gateway.DeviceError('device_offline_or_timeout'))):
            error,value=self.result('nx1_status',{})
            self.assertTrue(error);self.assertEqual(value['error'],'device_offline_or_timeout')
            gateway_issues._queue.join()

if __name__=='__main__':unittest.main()
