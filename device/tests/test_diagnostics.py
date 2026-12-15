# SPDX-License-Identifier: Apache-2.0
import ast,base64,copy,gzip,hashlib,hmac,json,os,re,sys,tempfile,unittest,zlib
from pathlib import Path
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit,parse_qs
root=Path(__file__).resolve().parent;sys.path.insert(0,str(root.parent))
import device_diagnostics as d
NOW=1797089400000
KEY='unit-test-only-key'
def line(sec,text):return '[INFO][2026-12-12 23:20:'+str(sec).zfill(2)+'.123][id=1] | '+text+'\n'
def voice(at=NOW-1000,text='合成错误问句'):
 return {'event_id':'voice-'+'a'*16+'-query_timeout','turn_id':'a'*16,'source':'voice','error_code':'query_timeout','phase':'query_timeout','module':'nx1-lsp','versions':{'module':'0.3.4'},'occurred_at_ms':at,'metadata':{'time_basis':'device_wall'},'user_utterance':text,'assistant_display':'合成显示','elapsed_ms':30,'stages':[{'name':'total_ms','elapsed_ms':30}]}

class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(dir=root);self.folder=Path(self.tmp.name).resolve();self.logs=self.folder/'logs';self.voices=self.folder/'voice';self.network=self.folder/'network';self.logs.mkdir();self.voices.mkdir();self.network.mkdir();self.day=self.logs/'2026-12-12';self.day.mkdir();self.file=self.day/'2026-12-12-23.log'
  self.flags=[patch.object(d.os,name,getattr(os,name,0),create=True) for name in ('O_NOFOLLOW','O_NONBLOCK')]
  for p in self.flags:p.start()
 def tearDown(self):
  for p in self.flags:p.stop()
  self.tmp.cleanup()
 def read(self,**kw):return d.read_diagnostics(key=KEY,root=self.logs,voice_root=self.voices,network_root=self.network,now_ms=NOW,include_state=False,**kw)
 def test_codes_no_private_payload(self):
  event=d.parse_event(line(1,'RNLocation.LifeLogConversationStore event=conversation_cleanup outcome=committed count=6'),'x',1)
  self.assertEqual(event['count'],6);self.assertEqual(event['source'],'lifelog');self.assertEqual(len(event['event_id']),64)
  for text in ('onAsrResult text=event=always_on_session_end PRIVATE','feature flags caption_timeout=true','[Caption] [CaptionService] config {"reconnect":"success"}','event=bt_disconnect_snapshot_load outcome=noop reason=empty','bluetooth disconnected=false'):
   self.assertIsNone(d.parse_event(line(2,text),'x',2))
  self.assertEqual(d.parse_event(line(2,'[Caption] [CaptionService] state: Link.disconnected'),'x',2)['code'],'caption_link_disconnected')
  self.assertEqual(d.parse_event(line(2,'event=bluetooth_lifecycle connection=connected'),'x',2)['code'],'bluetooth_link_connected')
 def test_pages_freeze_window_and_head(self):
  self.file.write_text(line(1,'event=always_on_session_end')+line(2,'event=always_on_socket_disconnect'))
  a=self.read(after_ms=NOW-900000,limit=1);self.assertTrue(a['has_more'])
  with self.file.open('a') as f:f.write(line(3,'event=always_on_session_end'))
  b=self.read(cursor=a['next_cursor'],limit=1)
  self.assertEqual(a['scan']['window_to_ms'],b['scan']['window_to_ms']);self.assertFalse(b['has_more'])
  fresh=self.read(after_ms=NOW-900000);self.assertEqual(len(fresh['events']),3)
  self.assertEqual([a['events'][0]['event_id'],b['events'][0]['event_id']],[x['event_id'] for x in fresh['events'][:2]])
 def test_limit_byte_boundary_no_lost_line(self):
  self.file.write_text(''.join(line(i,'event=always_on_session_end') for i in range(1,6)))
  all_events=[];cursor=None
  with patch.object(d,'MAX_BYTES',125):
   for _ in range(10):
    a=self.read(cursor=cursor) if cursor else self.read(after_ms=NOW-900000)
    self.assertLessEqual(a['scan']['bytes_read'],125);self.assertEqual(a['gaps'],[]);all_events.extend(a['events']);cursor=a['next_cursor']
    if not cursor:break
  self.assertEqual(len(all_events),5);self.assertEqual(len({x['event_id'] for x in all_events}),5)
 def test_cursor_signatures_window_and_expiry(self):
  self.file.write_text(line(1,'event=always_on_session_end')+line(2,'event=always_on_session_end'))
  a=self.read(after_ms=NOW-900000,limit=1);token=a['next_cursor']
  changed=token[:-1]+('1' if token[-1]=='0' else '0')
  with self.assertRaises(d.DiagnosticsError) as e:self.read(cursor=changed)
  self.assertEqual(e.exception.status,400)
  with self.assertRaises(d.DiagnosticsError) as e:d.decode_cursor(token,KEY,NOW+3600001)
  self.assertEqual(str(e.exception),'diagnostics_cursor_expired')
  with self.assertRaises(d.DiagnosticsError):self.read(cursor=token,after_ms=NOW-1)
 def test_truncated_file_has_gap(self):
  self.file.write_text(line(1,'event=always_on_session_end')+line(2,'event=always_on_session_end'))
  a=self.read(after_ms=NOW-900000,limit=1);self.file.write_text('')
  b=self.read(cursor=a['next_cursor']);self.assertEqual(b['gaps'][0]['code'],'official_log_rotated_or_truncated');self.assertFalse(b['scan']['complete_within_available_files'])
 def test_missing_days_persist_coverage_gap(self):
  self.file.write_text(line(1,'event=always_on_session_end')+line(2,'event=always_on_session_end'))
  a=self.read(after_ms=NOW-2*d.DAY_MS,limit=1);b=self.read(cursor=a['next_cursor'])
  self.assertTrue(a['gaps']);self.assertFalse(b['scan']['complete_within_available_files'])
 def test_oversized_line_is_gap_and_next_event_survives(self):
  self.file.write_text('x'*(d.MAX_LINE+20)+'\n'+line(1,'event=always_on_session_end'))
  a=self.read();self.assertEqual(len(a['events']),1)
  self.assertEqual(a['gaps'][0]['code'],'official_log_partial_or_oversized_line')
  self.assertFalse(a['scan']['complete_within_available_files'])
 def test_voice_schema_text_and_identity(self):
  row=voice(text='api_key=PRIVATE');name=str(row['occurred_at_ms'])+'-'+row['event_id']+'.json';(self.voices/name).write_text(json.dumps(row),encoding='utf8')
  a=self.read(after_ms=NOW-900000);e=a['events'][0]
  self.assertEqual(e['source'],'voice');self.assertEqual(e['diagnostic']['module'],'nx1-lsp');self.assertNotIn('PRIVATE',json.dumps(a));self.assertEqual(a['scan']['module_voice_files'],1)
  bad=copy.deepcopy(row);bad['source']='wechat'
  with self.assertRaises(ValueError):d.voice_event(json.dumps(bad).encode(),'voice/'+name)
  bad=copy.deepcopy(row);bad['extra']='raw'
  with self.assertRaises(ValueError):d.voice_event(json.dumps(bad).encode(),'voice/'+name)
 def test_voice_missing_never_claims_running(self):
  a=self.read();self.assertEqual(a['scan']['module_voice_files'],0);self.assertFalse(a['events'])
 def test_voice_file_waits_for_next_byte_budget_page(self):
  self.file.write_text(line(1,'ignored '+('x'*500)))
  row=voice();name=str(row['occurred_at_ms'])+'-'+row['event_id']+'.json';(self.voices/name).write_text(json.dumps(row))
  with patch.object(d,'MAX_BYTES',900):
   a=self.read();self.assertTrue(a['has_more']);self.assertLessEqual(a['scan']['bytes_read'],900)
   b=self.read(cursor=a['next_cursor']);self.assertFalse(b['has_more']);self.assertEqual(len(b['events']),1);self.assertLessEqual(b['scan']['bytes_read'],900)
 def test_network_values_only(self):
  raw='Active default network: 123\n NetworkAgentInfo{network{123} SSID: PRIVATE Transports: WIFI Capabilities: INTERNET&VALIDATED&NOT_VPN address=SECRET\n'
  self.assertEqual(d.network_state(raw),{'active_transport':'wifi','vpn':False,'validated':True});self.assertNotIn('PRIVATE',json.dumps(d.network_state(raw)))
  self.assertEqual(d.network_state('bad')['active_transport'],'unknown')
 def test_bomb_and_path_token_rejected(self):
  token=base64.urlsafe_b64encode(zlib.compress(b'x'*200000)).decode().rstrip('=');signed='d1.'+token+'.'+hmac.new(KEY.encode(),token.encode(),hashlib.sha256).hexdigest()
  with self.assertRaises(d.DiagnosticsError):d.decode_cursor(signed,KEY,NOW)
  state={'v':1,'from':NOW-1,'to':NOW,'files':[['../../private',1,0,1,1]],'index':0,'position':0,'skip':False,'gapped':False}
  with self.assertRaises(d.DiagnosticsError):self.read(cursor=d.encode_cursor(state,KEY))
 def test_http_auth_and_invalid_query(self):
  tree=ast.parse((root.parent/'records.py').read_text());node=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Handler')
  scope=dict(BaseHTTPRequestHandler=BaseHTTPRequestHandler,urlsplit=urlsplit,parse_qs=parse_qs,re=re,json=json,gzip=gzip,KEY=KEY,OfficialAppError=type('OfficialAppError',(Exception,),{}))
  exec(compile(ast.Module(body=[node],type_ignores=[]),'records.Handler','exec'),scope);h=object.__new__(scope['Handler']);h.authorized=lambda:True;out=[];h.respond=lambda c,x:out.append((c,x))
  with patch.object(d,'read_diagnostics',lambda **kw:{'received':list(kw)}):
   h.path='/v1/diagnostics?limit=100';h.do_GET();self.assertEqual(out[-1][0],200)
   h.path='/v1/diagnostics?path=secret';h.do_GET();self.assertEqual(out[-1][0],400)
   h.path='/v1/diagnostics?limit=1&limit=2';h.do_GET();self.assertEqual(out[-1][0],400)
   h.authorized=lambda:False;before=len(out);h.do_GET();self.assertEqual(len(out),before)

if __name__=='__main__':unittest.main(verbosity=2)
