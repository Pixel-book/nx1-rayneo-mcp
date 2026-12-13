# SPDX-License-Identifier: Apache-2.0
"""Synthetic, empty event files and sanitized connectivity shapes only."""
import json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import device_diagnostics as d
NOW=1800000000000
KEY='synthetic-test-key'
PHASE='guard_cell_vpn_valid_timeout_p0_t2_m0_i1'

class NetworkDiagnosticsTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve()
  self.logs=self.root/'logs';self.voice=self.root/'voice';self.network=self.root/'network'
  for p in (self.logs,self.voice,self.network):p.mkdir()
  for name in ('O_NOFOLLOW','O_NONBLOCK'):
   p=patch.object(d.os,name,getattr(os,name,0),create=True);p.start();self.addCleanup(p.stop)
 def event(self,at=NOW-1000,code='link_timeout',phase=PHASE,body=b''):
  p=self.network/(str(at)+'-'+code+'-'+phase+'.evt');p.write_bytes(body);return p
 def read(self,**kw):
  return d.read_diagnostics(key=KEY,root=self.logs,voice_root=self.voice,network_root=self.network,now_ms=NOW,include_state=False,**kw)
 def test_strict_names_accept_all_codes_and_context_fields(self):
  for code in d.NETWORK_CODES:
   for network in ('none','pending','cell_vpn_valid','wifi_direct_unknown','other_direct_valid'):
    phase='guard_'+network+'_https_p1_t6_m1_i0'
    event=d.network_event('network/'+str(NOW)+'-'+code+'-'+phase+'.evt')
    self.assertEqual(set(event),{'event_id','timestamp_ms','source','code','phase','count'})
    self.assertEqual(event['source'],'device_network');self.assertEqual(event['phase'],phase);self.assertEqual(event['count'],1)
  for bad in ('guard_cell_vpn_valid_timeout_p0_t7_m0_i1',PHASE.replace('_i1',''),PHASE.replace('_m0','_m2'),
              PHASE.replace('vpn','PRIVATE'),PHASE.replace('timeout','https://example.invalid'),PHASE.replace('_i1','_i2')):
   with self.assertRaises(ValueError):d.network_event('network/'+str(NOW)+'-link_timeout-'+bad+'.evt')
  with self.assertRaises(ValueError):d.network_event('../'+str(NOW)+'-link_timeout-'+PHASE+'.evt')
  with self.assertRaises(ValueError):d.network_event('network/'+str(NOW)+'-link_unrecognized-'+PHASE+'.evt')
 def test_zero_byte_files_only_and_stable_ids(self):
  p=self.event();first=self.read();event=first['events'][0]
  self.assertEqual(first['scan']['bytes_read'],0);self.assertEqual(first['scan']['module_network_files'],1)
  self.assertEqual(first['time_basis'],'official_log_timestamp')
  p.unlink();self.event();self.assertEqual(self.read()['events'][0]['event_id'],event['event_id'])
  p.write_bytes(b'PRIVATE BODY MUST NOT BE READ')
  result=self.read();self.assertFalse(result['events']);self.assertIn('network_event_invalid',[g['code'] for g in result['gaps']])
  self.assertNotIn('PRIVATE',json.dumps(result))
 def test_frozen_head_pagination_ignores_new_files_until_next_scan(self):
  for i in range(5):self.event(NOW-100+i)
  first=self.read(limit=2);self.event(NOW-90);all_events=list(first['events']);page=first
  while page['has_more']:
   page=self.read(cursor=page['next_cursor'],limit=2);all_events.extend(page['events'])
   self.assertEqual(page['scan']['window_to_ms'],first['scan']['window_to_ms'])
  self.assertEqual(len(all_events),5);self.assertEqual(len({e['event_id'] for e in all_events}),5)
  self.assertEqual(len(self.read()['events']),6)
 def test_changed_file_between_pages_is_gap_not_event(self):
  self.event(NOW-20);p=self.event(NOW-10);first=self.read(limit=1);p.write_bytes(b'x')
  second=self.read(cursor=first['next_cursor']);self.assertFalse(second['events'])
  self.assertIn('network_event_invalid_or_changed',[g['code'] for g in second['gaps']])
 def test_maximum_128_and_bounded_signed_cursor(self):
  for i in range(160):self.event(NOW-1000+i)
  result=self.read(limit=1);cursor=result['next_cursor'];self.assertLessEqual(len(cursor),32768)
  decoded=d.decode_cursor(cursor,KEY,NOW)
  self.assertEqual(len(decoded['files']),128);self.assertEqual(result['scan']['module_network_files'],128)
  self.assertIn('network_event_file_limit',[g['code'] for g in result['gaps']])
  self.assertEqual(result['events'][0]['timestamp_ms'],NOW-1000+32)
 def test_legacy_cursor_is_still_valid_and_event_namespace_cannot_escape(self):
  state={'v':1,'from':NOW-100,'to':NOW,'files':[],'index':0,'position':0,'skip':False,'gapped':False}
  self.assertFalse(self.read(cursor=d.encode_cursor(state,KEY))['has_more'])
  state['files']=[['network/../../PRIVATE',0,0,1,1]]
  with self.assertRaises(d.DiagnosticsError):self.read(cursor=d.encode_cursor(state,KEY))
 def test_time_filter_and_future_event_excluded(self):
  self.event(NOW-2000000);self.event(NOW+1);self.event(NOW-10)
  self.assertEqual(len(self.read()['events']),1)
 @unittest.skipUnless(sys.platform.startswith(('linux','android')),'POSIX symlink required')
 def test_symlink_event_not_followed(self):
  target=self.root/'private';target.write_bytes(b'')
  p=self.network/(str(NOW-1)+'-link_timeout-'+PHASE+'.evt');p.symlink_to(target)
  result=self.read();self.assertFalse(result['events']);self.assertIn('network_event_invalid',[g['code'] for g in result['gaps']])
 def test_mixed_vpn_agent_on_physical_default_is_device_presence(self):
  raw='Active default network: 1\n NetworkAgentInfo{network{1} state: CONNECTED Transports: CELLULAR Capabilities: INTERNET&VALIDATED&NOT_VPN\n NetworkAgentInfo{network{2} state: CONNECTED Transports: WIFI|VPN Capabilities: INTERNET&VALIDATED PRIVATE_ADDRESS\n'
  self.assertEqual(d.network_state(raw),{'active_transport':'cellular','vpn':True,'validated':True})
  self.assertNotIn('PRIVATE',json.dumps(d.network_state(raw)))
  active_vpn=raw.replace('Active default network: 1','Active default network: 2')
  self.assertEqual(d.network_state(active_vpn)['active_transport'],'wifi')
  self.assertTrue(d.network_state(active_vpn.replace('WIFI|VPN','CELLULAR&VPN'))['vpn'])
 def test_disconnected_or_noninternet_vpn_never_marks_present(self):
  base='Active default network: 1\n NetworkAgentInfo{network{1} state: CONNECTED Transports: WIFI Capabilities: INTERNET&VALIDATED&NOT_VPN\n'
  for extra in ('state: DISCONNECTED Transports: WIFI|VPN Capabilities: INTERNET&VALIDATED',
                'state: CONNECTED Transports: VPN Capabilities: VALIDATED',
                'state: DISCONNECTING Transports: CELLULAR|VPN Capabilities: INTERNET'):
   self.assertFalse(d.network_state(base+' NetworkAgentInfo{network{2} '+extra)['vpn'])
  self.assertIsNone(d.network_state('unavailable')['vpn'])

if __name__=='__main__':unittest.main()
