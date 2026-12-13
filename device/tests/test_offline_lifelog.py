# SPDX-License-Identifier: Apache-2.0
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
from offline_lifelog import DeviceJournal, Watch, worker
from offline_readers import current_snapshot
from offline_lifelog_store import _hash, _normalise, LifelogService, LifelogError
from rayneo_lifelog import page
NOW=1800000000000

def row(number=0,text='synthetic',updated=NOW):
    r={'segment_id':_hash(['segment',number]),'task_id':_hash(['task',0]),'round_id':str(number),
       'role':'user','text':text,'finished':True,'first_seen_ms':NOW-1000+number,'updated_ms':updated}
    r['revision']=_hash(r);return r

def envelope(rows,identity='a'*64):
    return {'source':'official_active_lifelog_cache','state':'available' if rows else 'empty',
      'source_identity':identity,'snapshot_id':_hash(rows),'as_of_ms':NOW+10000,
      'segments':copy.deepcopy(rows),'total':len(rows),'count':len(rows),'has_more':False,'next_offset':None,
      'coverage':{'complete_day':False,'retention_verified':False}}

class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.source=self.base/'source';self.source.write_bytes(b'synthetic')
        self.rows=[row()];self.identity='a'*64;self.now=NOW+10000;self.calls=0
        def snap():self.calls+=1;return envelope(self.rows,self.identity)
        self.snap=snap
        self.j=DeviceJournal(self.base/'private',snap,lambda:(self.source,self.identity),lambda:self.now)
    def changed(self):
        self.source.write_bytes(self.source.read_bytes()+b'x');self.now+=1000
    def test_offline_collect_clear_restart_reconnect_and_no_duplicate(self):
        self.j.observe();self.rows=[row(),row(1)];self.changed();self.j.observe()
        self.rows=[];self.changed();self.j.observe()
        restarted=DeviceJournal(self.base/'private',self.snap,lambda:(self.source,self.identity),lambda:self.now)
        data=restarted.read();self.assertEqual(data['total'],2);self.assertFalse(data['coverage']['complete_day'])
        server=LifelogService(self.base/'server',reader=lambda *a,**k:restarted.read(),clock=lambda:self.now)
        self.assertEqual(server.refresh()['changed'],2);self.assertEqual(server.refresh()['changed'],0)
        self.assertEqual(server.read()['total'],2)
    def test_revision_same_id_and_old_revision_cannot_roll_back(self):
        self.j.observe();self.rows=[row(text='synthetic correction',updated=NOW+1000)];self.changed();self.j.observe()
        self.assertEqual(self.j.read()['segments'][0]['text'],'synthetic correction')
        self.rows=[row()];self.changed();self.j.observe()
        self.assertEqual(self.j.read()['segments'][0]['text'],'synthetic correction')
    def test_no_change_stat_skips_full_read(self):
        self.j.observe();count=self.calls
        for _ in range(4):self.j.observe();self.j.read()
        self.assertEqual(self.calls,count)
    def test_source_account_change_blocks_old_text(self):
        self.j.observe();self.identity='b'*64
        with self.assertRaisesRegex(LifelogError,'identity_changed'):self.j.read()
        self.identity='a'*64;self.assertEqual(self.j.read()['total'],1)
    def test_mid_snapshot_account_change_commits_nothing(self):
        def switched():self.identity='b'*64;return envelope(self.rows,'a'*64)
        self.j.snapshot=switched
        with self.assertRaisesRegex(LifelogError,'account_changed'):self.j.observe()
        with self.j.store._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],0)
    def test_invalid_partial_observation_commits_nothing(self):
        self.j.snapshot=lambda:dict(envelope(self.rows),has_more=True,total=2)
        with self.assertRaisesRegex(LifelogError,'incomplete_ingest'):self.j.observe()
        with self.j.store._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],0)
    def test_source_failure_never_labels_old_cache_fresh(self):
        self.j.observe();self.changed()
        self.j.snapshot=lambda:(_ for _ in ()).throw(ValueError('PRIVATE SENTINEL'))
        data=self.j.read();self.assertTrue(data['stale']);self.assertTrue(data['coverage']['local_stale'])
        with self.j.store._db() as db:
            error=self.j.store._get(db,'last_error');self.assertNotIn('PRIVATE',json.dumps(error))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],1)
        self.j.snapshot=self.snap;self.j.read()
        with self.j.store._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM gaps WHERE end_ms IS NULL').fetchone()[0],0)
    def test_deleted_cache_same_profile_returns_stale_but_unknown_profile_blocks(self):
        self.j.observe();self.source.unlink()
        data=self.j.read();self.assertTrue(data['stale']);self.assertEqual(data['total'],1)
        self.j.identity=lambda:(_ for _ in ()).throw(LifelogError('lifelog_profile_ambiguous'))
        with self.assertRaisesRegex(LifelogError,'profile_ambiguous'):self.j.read()
    @unittest.skipUnless(sys.platform.startswith(('linux','android')),'POSIX permissions required')
    def test_private_directory_and_database_permissions(self):
        import stat
        self.assertEqual(stat.S_IMODE(self.j.root.stat().st_mode),0o700)
        self.assertEqual(stat.S_IMODE(self.j.store.path.stat().st_mode),0o600)
    def test_pause_keeps_old_data_without_new_reads(self):
        self.j.observe();(self.j.root/'paused').write_text('');self.rows.append(row(1));self.changed()
        calls=self.calls;data=self.j.read();self.assertEqual(self.calls,calls)
        self.assertTrue(data['coverage']['local_collection_paused']);self.assertEqual(data['total'],1)
        (self.j.root/'paused').unlink();self.assertEqual(self.j.read()['total'],2)
    def test_capacity_failure_preserves_prior_rows(self):
        self.j.observe();self.rows.append(row(1));self.changed()
        with patch('offline_lifelog.MAX_SEGMENTS',1):
            with self.assertRaisesRegex(LifelogError,'local_capacity'):self.j.observe()
        with self.j.store._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],1)
    def test_pagination_incremental_and_stale_cursor(self):
        self.rows=[row(i) for i in range(7)];first=self.j.read(limit=3)
        later=self.j.read(limit=3,offset=3,snapshot_id=first['snapshot_id'])
        self.assertEqual(len({r['segment_id'] for r in first['segments']+later['segments']}),6)
        self.assertEqual(self.j.read(after_updated_ms=NOW)['count'],7)
        self.rows[0]=row(0,updated=NOW+1000);self.changed()
        with self.assertRaisesRegex(LifelogError,'snapshot_changed'):self.j.read(limit=3,offset=3,snapshot_id=first['snapshot_id'])
    def test_query_limits_and_date(self):
        for query in ({'limit':101},{'offset':1},{'date':'bad'},{'after_updated_ms':-1}):
            with self.assertRaises(LifelogError):self.j.read(**query)
        self.assertEqual(self.j.read(date='2030-01-01')['total'],0)
    def test_normalise_accepted_by_existing_server(self):
        data=self.j.read();self.assertEqual(len(_normalise(data)),1)
        self.assertEqual(data['source_identity'],'a'*64)
    def test_transaction_rolls_back_all_rows_on_conflict(self):
        self.j.observe();bad=row(0);bad['task_id']='c'*64;bad['revision']=_hash(bad)
        self.rows=[row(1),bad];self.changed()
        with self.assertRaisesRegex(LifelogError,'identity_conflict'):self.j.observe()
        with self.j.store._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],1)
    def test_complete_snapshot_matches_existing_reader_ids(self):
        raw=[{'taskRoundKey':'synthetic-task:1','taskId':'synthetic-task','roundId':'1','role':'user',
              'text':'synthetic text','finished':True,'firstSeenAtMs':NOW,'updatedAtMs':NOW+1}]
        expected=page(raw,account='77',source_modified_ms=NOW,now_ms=NOW+2)
        with patch('offline_readers.location',return_value=(self.source,'77')),patch('offline_readers.read_rows',return_value=(raw,NOW)):
            got=current_snapshot()
        self.assertEqual(got['segments'],expected['segments']);self.assertEqual(got['snapshot_id'],expected['snapshot_id'])
    @unittest.skipUnless(sys.platform.startswith(('linux','android')),'Linux inotify required')
    def test_actual_inotify_atomic_replacement_and_no_source_write(self):
        watcher=Watch(self.source);self.addCleanup(watcher.close)
        replace=self.source.with_suffix('.new');replace.write_bytes(b'replacement');replace.replace(self.source)
        self.assertTrue(watcher.wait(.5));before=self.source.read_bytes()
        self.assertFalse(watcher.wait(.02));self.assertEqual(self.source.read_bytes(),before)
    def test_worker_installs_watch_before_read_and_is_throttled(self):
        events=[];stop=threading.Event()
        class FakeWatch:
            def __init__(self,path):events.append('watch')
            def wait(self,seconds):stop.set();return False
            def close(self):events.append('close')
        original=self.j.observe
        def observed():events.append('read');return original()
        self.j.observe=observed
        worker(self.j,stop,FakeWatch,minimum_seconds=.01,idle_seconds=.01)
        self.assertEqual(events,['watch','read','close'])

if __name__=='__main__':unittest.main()
