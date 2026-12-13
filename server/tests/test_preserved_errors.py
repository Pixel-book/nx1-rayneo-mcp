import json,sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import gateway

class PreservedSourceErrors(unittest.TestCase):
    def test_account_errors_keep_status_only_on_authenticated_records_paths(self):
        with patch.object(gateway,'read_token',return_value='synthetic-token'),patch.object(gateway,'fetch') as fetch:
            for path,code in [('/v1/lifelog?limit=1','lifelog_account_changed'),('/v1/caption-preserved?view=sessions','caption_account_changed')]:
                fetch.return_value=(409,{},json.dumps({'error':code}).encode())
                with self.assertRaises(gateway.DeviceError) as caught:
                    gateway.private_fetch(gateway.RECORDS_PORT,path,Path('unused'))
                self.assertEqual((str(caught.exception),caught.exception.status),(code,409))
                self.assertIn('Authorization',fetch.call_args.kwargs['headers'])

    def test_unrelated_paths_and_unbounded_error_text_remain_generic(self):
        with patch.object(gateway,'read_token',return_value='synthetic-token'),patch.object(gateway,'fetch') as fetch:
            for port,path,code in [(gateway.RECORDS_PORT,'/v1/records','lifelog_account_changed'),
                (gateway.ARC_PORT,'/v1/lifelog','lifelog_account_changed'),
                (gateway.RECORDS_PORT,'/v1/caption-preserved','private transcript content')]:
                fetch.return_value=(409,{},json.dumps({'error':code}).encode())
                with self.assertRaises(gateway.DeviceError) as caught:gateway.private_fetch(port,path,Path('unused'))
                self.assertEqual(str(caught.exception),'device_feature_unavailable')

    def test_public_tool_still_requires_arc_authorization(self):
        with patch.object(gateway,'verify_session',return_value=gateway.Response('denied',status=401)), \
             patch.object(gateway,'execute') as execute:
            result=gateway.app.test_client().post('/mcp',json={'jsonrpc':'2.0','id':1,'method':'tools/call',
              'params':{'name':'rayneo_class_capture_status','arguments':{}}})
            self.assertEqual(result.status_code,401);execute.assert_not_called()

if __name__=='__main__':unittest.main()
