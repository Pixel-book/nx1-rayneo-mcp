"""Actual Flask MCP dispatch and ARC authorization; local capture service double only."""
from contextlib import ExitStack
import json,sys,types,unittest
from pathlib import Path
from unittest.mock import patch
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
import gateway
ID='c'*32
class CaptureError(Exception):
    def __init__(self,code,status=400):self.code,self.status=code,status
class Service:
    calls=[]
    def __init__(self,root):self.root=root
    def result(self,action,args):
        self.calls.append((action,args));return {'state':'stopped' if action=='stop' else 'active','capture_id':ID,'synthetic':True}
    def start(self,**args):return self.result('start',args)
    def status(self,**args):return self.result('status',args)
    def stop(self,**args):return self.result('stop',args)
    def read(self,**args):return self.result('read',args)
    def settings(self,**args):return self.result('settings',args)
class CaptureGatewayTest(unittest.TestCase):
    def setUp(self):
        Service.calls=[];self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(sys.modules,{'capture_service':types.SimpleNamespace(CaptureService=Service,CaptureError=CaptureError)}))
        self.stack.enter_context(patch.object(gateway.workbench_bridge,'available',return_value=False))
        self.arc=self.stack.enter_context(patch.object(gateway,'arc_forward',side_effect=self.authorized))
        self.client=gateway.app.test_client()
    @staticmethod
    def authorized(body,session=True):
        result={'tools':[]} if body['method']=='tools/list' else {}
        return 200,{'content-type':'application/json'},json.dumps({'jsonrpc':'2.0','id':body['id'],'result':result}).encode()
    def call(self,action,args):
        return self.client.post('/mcp',json={'jsonrpc':'2.0','id':'fixture','method':'tools/call','params':{'name':'rayneo_class_capture_'+action,'arguments':args}},headers={'Authorization':'Bearer synthetic-only'})
    def test_catalog_annotations(self):
        response=self.client.post('/mcp',json={'jsonrpc':'2.0','id':'fixture','method':'tools/list'})
        tools={t['name']:t for t in response.json['result']['tools']}
        for action,read in (('start',False),('stop',False),('read',True),('status',True),('settings',False)):
            with self.subTest(action=action):
                self.assertIs(tools['rayneo_class_capture_'+action]['annotations']['readOnlyHint'],read)
                self.assertFalse(tools['rayneo_class_capture_'+action]['inputSchema']['additionalProperties'])
        self.assertFalse(Service.calls)
    def test_routes_verify_arc_before_service(self):
        for action,args in (('start',{'request_id':'class-fixture','duration_minutes':90,'poll_seconds':45}),
                            ('status',{}),('stop',{'capture_id':ID}),('read',{'capture_id':ID,'view':'changes','limit':10,'cursor':'fixture'}),
                            ('read',{'capture_id':ID,'view':'timeline','anchor_ms':1000000,'before_seconds':600,'after_seconds':30}),
                            ('settings',{'mode':'on','duration_minutes':180})):
            with self.subTest(action=action):
                before=len(self.arc.call_args_list)
                r=self.call(action,args)
                self.assertFalse(r.json['result']['isError'])
                self.assertEqual(Service.calls[-1],(action,args))
                self.assertEqual(self.arc.call_args_list[before].args[0]['method'],'ping')
    def test_revoked_arc_never_reaches_capture(self):
        self.arc.return_value=(401,{'content-type':'application/json'},b'{"error":"unauthorized"}');self.arc.side_effect=None
        for action,args in (('start',{'request_id':'class-fixture'}),('status',{}),('stop',{'capture_id':ID}),('read',{'capture_id':ID}),('settings',{'mode':'on'})):
            self.assertEqual(self.call(action,args).status_code,401)
        self.assertFalse(Service.calls)
        r=self.client.post('/mcp',json={'jsonrpc':'2.0','id':'fixture','method':'tools/list'})
        self.assertEqual(r.status_code,401);self.assertNotIn('rayneo_class_capture',r.text)
    def test_invalid_fields_never_reach_service(self):
        for action,args in (('start',{'request_id':'class-fixture','duration_minutes':True}),
                            ('start',{'request_id':'class-fixture','duration_minutes':721}),
                            ('start',{'request_id':'class-fixture','poll_seconds':1}),
                            ('start',{'request_id':'class-fixture','url':'http://other'}),
                            ('stop',{'capture_id':'../../etc/passwd'}),('read',{'capture_id':ID,'view':'shell'}),
                            ('read',{'capture_id':ID,'limit':101}),('read',{'capture_id':ID,'cursor':'x'*513}),
                            ('settings',{'mode':'invalid'}),('settings',{'duration_minutes':181}),
                            ('start',{'request_id':'class-fixture','backfill_seconds':10801})):
            with self.subTest(args=args):self.assertTrue(self.call(action,args).json['result']['isError'])
        self.assertFalse(Service.calls)
    def test_fixed_capture_error(self):
        with patch.object(Service,'start',side_effect=CaptureError('active_capture_exists',409)):
            r=self.call('start',{'request_id':'class-fixture'})
        value=json.loads(r.json['result']['content'][0]['text'])
        self.assertTrue(r.json['result']['isError']);self.assertEqual(value,{'error':'active_capture_exists'})
    def test_storage_unavailable_is_tool_error(self):
        with patch.object(Service,'__init__',side_effect=CaptureError('capture_storage_unavailable',503)):
            r=self.call('status',{})
        self.assertTrue(r.json['result']['isError'])
        self.assertEqual(json.loads(r.json['result']['content'][0]['text']),{'error':'capture_storage_unavailable'})
if __name__=='__main__':unittest.main()
