# SPDX-License-Identifier: Apache-2.0
import copy
from pathlib import Path
import sys,tempfile,unittest
HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
from offline_captions import CaptionJournal,CaptionError,CaptionWatch

NOW=1800000000000
def snapshot(start=NOW-1000,text='synthetic captions',revision=1):
 return {'state':'active','as_of_ms':NOW,'session_started_ms':start,'cache_updated_ms':NOW,
  'revision':revision,'seconds':10800,'window_from_ms':NOW-10800000,'window_to_ms':NOW+1,
  'segments':[{'start_ms':start,'end_ms':start+100,'text':text,'is_final':True,'text_truncated':False}],
  'earlier_segments_omitted':0,'partial':False}

class CaptionTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
  self.profile=self.root/'profile';self.folder=self.profile/'session_realtime_intake/v1';self.folder.mkdir(parents=True)
  self.file=self.folder/('a'*40+'.json.gz');self.file.write_bytes(b'fixture')
  self.identity='a'*64;self.snap=snapshot()
  self.j=CaptionJournal(lambda:copy.deepcopy(self.snap),self.root/'private',lambda:(self.folder/'_events',self.identity),lambda:NOW+10000)
  self.addCleanup(self.j.journal.close)
 def changed(self):self.file.write_bytes(self.file.read_bytes()+b'x')
 def test_collect_clear_offline_restart_keeps_session_and_original_timestamps(self):
  self.j.observe();self.file.unlink();self.snap={'state':'no_active_session','as_of_ms':NOW+1,'segments':[]};self.j.observe()
  self.j.journal.close()
  self.j=CaptionJournal(lambda:copy.deepcopy(self.snap),self.root/'private',lambda:(self.folder/'_events',self.identity),lambda:NOW+10000)
  self.addCleanup(self.j.journal.close)
  index=self.j.read();self.assertEqual(index['total'],1)
  result=self.j.read(view='session',session_id=index['sessions'][0]['session_id'])
  self.assertTrue(result['historical']);self.assertEqual(result['segments'][0]['start_ms'],NOW-1000)
  self.assertEqual(result['segments'][0]['text'],'synthetic captions')
 def test_revision_upsert_no_duplicate_and_multiple_sessions_remain_distinct(self):
  self.j.observe();self.snap=snapshot(text='synthetic fixed',revision=2);self.changed();self.j.observe()
  self.assertEqual(self.j.read()['sessions'][0]['segment_count'],1)
  old=self.j.read()['sessions'][0]['session_id'];self.snap=snapshot(start=NOW-500);self.changed();self.j.observe()
  self.assertEqual(self.j.read()['total'],2)
  self.assertEqual(self.j.read(view='session',session_id=old)['segments'][0]['text'],'synthetic fixed')
 def test_account_change_never_returns_old_session(self):
  self.j.observe();self.identity='b'*64
  with self.assertRaisesRegex(CaptionError,'account_changed'):self.j.read()
 def test_unknown_identity_never_returns_old_session_and_is_machine_distinct(self):
  self.j.observe();self.j.identity=lambda:(_ for _ in ()).throw(ValueError('private profile details'))
  with self.assertRaisesRegex(CaptionError,'caption_identity_unverified'):self.j.read()
 def test_live_reader_error_preserves_archive_and_flags_gap(self):
  self.j.observe();self.j.failure(ValueError('private sentinel'))
  page=self.j.read();self.assertEqual(page['total'],1)
  self.assertIn('local_collection_failed',page['coverage']['gaps'])
  self.assertNotIn('private sentinel',str(page))
 def test_synthetic_server_journal_replay_is_idempotent(self):
  from offline_caption_store import LiveJournal
  self.j.observe();sid=self.j.read()['sessions'][0]['session_id'];value=self.j.read(view='session',session_id=sid)
  server=LiveJournal(self.root/'server.db');self.addCleanup(server.close)
  first=server.apply('archive-session-'+sid,value);second=server.apply('archive-session-'+sid,value)
  self.assertEqual(first['upserts'],1);self.assertEqual(second['upserts'],0)
 def test_3h_boundary_and_cursor_validation(self):
  self.j.observe();sid=self.j.read()['sessions'][0]['session_id']
  with self.assertRaisesRegex(CaptionError,'window'):self.j.read(view='session',session_id=sid,from_ms=0,to_ms=NOW)
  with self.assertRaisesRegex(CaptionError,'snapshot_required'):self.j.read(offset=1)
  first=self.j.read(view='session',session_id=sid)
  self.snap=snapshot(text='changed',revision=2);self.changed();self.j.observe()
  with self.assertRaisesRegex(CaptionError,'snapshot_changed'):self.j.read(view='session',session_id=sid,snapshot_id=first['snapshot_id'])
 def test_session_pagination_covers_each_segment_once(self):
  self.snap['segments']=[{'start_ms':NOW-1000+i,'end_ms':NOW-900+i,'text':'synthetic '+str(i),'is_final':True,'text_truncated':False} for i in range(7)]
  self.j.observe();sid=self.j.read()['sessions'][0]['session_id'];first=self.j.read(view='session',session_id=sid,limit=3)
  rows=list(first['segments']);current=first
  while current['has_more']:
   current=self.j.read(view='session',session_id=sid,limit=3,offset=current['next_offset'],snapshot_id=first['snapshot_id'])
   rows.extend(current['segments'])
  self.assertEqual(len(rows),7);self.assertEqual(len({x['start_ms'] for x in rows}),7)
 def test_invalid_query_and_pause(self):
  for args in ({'view':'other'},{'limit':101},{'session_id':'not_valid'},{'view':'session'}):
   with self.assertRaises(CaptionError):self.j.read(**args)
  (self.j.root/'paused').write_text('');self.assertTrue(self.j.observe()['paused']);self.assertEqual(self.j.read()['total'],0)
 @unittest.skipUnless(sys.platform.startswith(('linux','android')),'inotify requires Linux')
 def test_real_inotify_detects_intake_creation_and_ignores_unrelated(self):
  watch=CaptionWatch(self.folder/'_events',r'[a-f0-9]{40}\.json\.gz');self.addCleanup(watch.close)
  (self.folder/'unrelated.txt').write_text('synthetic');self.assertFalse(watch.wait(.02))
  self.changed();self.assertTrue(watch.wait(.5))

if __name__=='__main__':unittest.main()
