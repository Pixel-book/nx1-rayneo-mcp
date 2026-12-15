"""Synthetic phone journal -> existing preserved collector -> live timeline, no phone I/O."""
import gzip
import importlib.util
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from capture_preserved import PreservedCaptureSync, history
from capture_service import CaptureError, _fetch_window
from offline_captions import CaptionJournal

START = 1_800_000_000_000
MINUTE = 60_000


def segment(index, text=None, step=MINUTE):
    at = START + step * index
    return dict(start_ms=at, end_ms=None if not index else at + 300,
                text=text or f"synthetic {index}", is_final=True, text_truncated=False)


class CaptionRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "intake"
        self.source.mkdir()
        self.now = START
        self.clock = lambda: self.now
        self.pages = []
        self.offline = False
        self.reboot()

    def reboot(self):
        if hasattr(self, 'phone'):
            self.phone.journal.close()
        self.phone = CaptionJournal(lambda: self.snapshot, self.root / "phone",
                                    lambda: (self.source / "_events", "a" * 64), self.clock)
        self.addCleanup(self.phone.journal.close)
        self.sync = PreservedCaptureSync(self.root / "server", reader=self.read_phone, clock=self.clock)

    def read_phone(self, route, query, timeout):
        self.assertEqual(route, "/v1/caption-preserved")
        self.assertLessEqual(timeout, 8)
        if self.offline:
            raise TimeoutError("synthetic network loss")
        self.pages.append(query)
        return self.phone.read(**query)

    def observe(self, minute, rows, revision, lower=START, start=START):
        self.now = START + minute * MINUTE
        # A file change wakes the normal observer, without using OEM storage or a microphone.
        (self.source / str(revision)).touch()
        self.snapshot = dict(state="active", as_of_ms=self.now, session_started_ms=start,
                             cache_updated_ms=self.now, revision=revision, seconds=10800,
                             window_from_ms=lower, window_to_ms=self.now + 1,
                             segments=rows, earlier_segments_omitted=0, partial=False)
        self.assertTrue(self.phone.observe()["accepted"])

    def collect(self):
        result = self.sync.collect(force=True)
        self.assertTrue(result["ok"], result)
        return result

    def test_three_hours_pause_twelve_minutes_reboot_revision_and_cursor_replay(self):
        self.observe(5, [segment(i) for i in range(5)], 1)
        self.collect()
        capture = history(self.sync.service)['items'][0]['capture_id']
        read = self.sync.service.read
        saved = read(capture)
        self.offline = True
        for n in (9, 13, 17):
            self.observe(n, [segment(i) for i in range(n - 4, n)], n, START + (n - 4)*MINUTE)
            self.assertFalse(self.sync.collect(force=True)['ok'])
        self.reboot()
        self.offline = False
        self.assertEqual(self.collect()['changed'], 12)
        read = self.sync.service.read
        delta = read(capture, cursor=saved['next_cursor'])
        self.assertEqual([t['data']['text'] for t in delta['events'] if t['kind'] == 'upsert'],
                         [f"synthetic {i}" for i in range(5, 17)])
        self.assertEqual(self.collect()['imported'], 0)
        self.assertEqual(read(capture, cursor=delta['next_cursor'])['events'], [])
        rows = [segment(i) for i in range(180) if i != 6]
        rows[5] = segment(5, "revised text")
        self.observe(180, rows, 180)
        self.collect()
        delta = read(capture, cursor=delta['next_cursor'])
        self.assertTrue(any(t['kind'] == 'delete' for t in delta['events']))
        self.assertTrue(any(t['kind'] == 'upsert' and t['data']['text'] == 'revised text'
                            for t in delta['events']))
        page = read(capture, view="timeline", from_ms=START, to_ms=self.now, limit=23)
        result = list(page['segments'])
        while page['has_more']:
            page = read(capture, view="timeline", cursor=page["next_cursor"], limit=23)
            result.extend(page['segments'])
        self.assertEqual([t['text'] for t in result], [t['text'] for t in rows])
        self.assertEqual(len({t['segment_id'] for t in result}), len(rows))
        self.assertTrue(page['partial'])  # Even fully imported observations cannot prove a complete lecture.
        self.assertEqual(page["coverage"], "observed_segments_only")

    def test_initial_three_hour_offline_import_never_loses_first_segment(self):
        rows = [segment(i, str(i) + " synthetic" * 65, step=5400) for i in range(2000)]
        self.observe(180, rows, 1)
        self.reboot()
        result = self.collect()
        self.assertEqual(result['changed'], 2000)
        pages = [q for q in self.pages if q['view']=='session']
        self.assertGreater(len(pages), 1)
        self.assertIn("snapshot_id", pages[1])
        entry = history(self.sync.service)['items'][0]
        first = self.sync.service.read(entry['capture_id'], view="timeline", limit=1)
        self.assertEqual(first['segments'][0]['text'], rows[0]['text'])
        second = self.sync.service.read(entry['capture_id'], view="timeline", cursor=first["next_cursor"], limit=1)
        self.assertEqual(second['segments'][0]['text'], rows[1]['text'])
        self.assertEqual(self.collect()['changed'], 0)

    def test_real_reader_long_active_window_uses_same_snapshot_on_every_page(self):
        import device_config
        import gateway
        # Load the unmodified phone reader with a generated local test key only.
        key=self.root/'synthetic-key'
        key.write_text(secrets.token_urlsafe(32),encoding='ascii')
        path=Path(__file__).resolve().parents[2]/'device'/'records.py'
        spec=importlib.util.spec_from_file_location('synthetic_caption_reader',path)
        reader=importlib.util.module_from_spec(spec)
        with patch.object(device_config,'TOKEN_FILE',key):
            spec.loader.exec_module(reader)
        if os.name=='nt':
            self.enterContext(patch.object(reader,'open_file',lambda path:path.open('rb')))
        folder=self.root/'session_realtime_intake'/'v1'
        folder.mkdir(parents=True)
        cache=self.root/'session_detail_cache'/'v1'
        live=folder/('a'*40+'.json.gz')
        clips=[dict(startTimeMs=START+5400*i,endTimeMs=START+5400*i+1200,
                    sourceText=str(i)+' synthetic'*70,isFinal=True) for i in range(2000)]
        live.write_bytes(gzip.compress(json.dumps(dict(sessionType='caption',transcript={
            'startedAtMs':START,'endedAtMs':None,'revision':1,'utterances':clips})).encode()))
        self.now=START+180*MINUTE
        os.utime(live,(self.now/1000,self.now/1000))
        requests=[]
        def fetch(route,query,timeout):
            self.assertEqual(route,'/v1/live-captions')
            requests.append(query)
            return reader.live_captions(cache,now_ms=self.now+len(requests),**query)
        with patch.object(gateway,'read_records',side_effect=fetch):
            actual=_fetch_window(limit=10000,offset=0,seconds=10800,from_ms=START,to_ms=self.now+1)
        self.assertGreater(len(requests),1)
        for query in requests[1:]:
            self.assertEqual(query['snapshot_id'],actual['snapshot_id'])
        self.assertEqual(len(actual['segments']),2000)
        self.assertFalse(actual['partial'])
        self.assertEqual([x['text'] for x in actual['segments']],[x['sourceText'] for x in clips])

    def test_revision_after_class_replays_earlier_window_without_boundary_duplicates(self):
        rows = [segment(i) for i in range(181)]
        self.observe(180, rows, 1)
        self.observe(183, [segment(182)], 2, lower=START + 181*MINUTE)
        self.assertEqual(self.collect()['changed'], 182)
        capture = history(self.sync.service)['items'][0]['capture_id']
        first = self.sync.service.read(capture, view='timeline', from_ms=START, to_ms=START+MINUTE)
        self.assertEqual([row['text'] for row in first['segments']], ['synthetic 0'])
        self.assertEqual(sum(page['view']=='session' for page in self.pages), 2)

    def test_revision_mid_timeline_keeps_original_pages_then_new_delta(self):
        self.observe(5, [segment(i) for i in range(5)], 1)
        self.collect()
        capture = history(self.sync.service)['items'][0]['capture_id']
        first = self.sync.service.read(capture, view='timeline', limit=2)
        self.observe(6, [segment(0),segment(1),segment(2,'corrected'),segment(4)], 2)
        self.collect()
        second = self.sync.service.read(capture, view='timeline', cursor=first['next_cursor'])
        self.assertEqual([x['text'] for x in second['segments']], [f'synthetic {n}' for n in (2,3,4)])
        self.assertEqual(first['snapshot_cursor'], second['snapshot_cursor'])
        delta = self.sync.service.read(capture, cursor=first['snapshot_cursor'])
        self.assertEqual([e['kind'] for e in delta['events']], ['delete','upsert'])
        self.assertEqual(delta['events'][1]['data']['text'], 'corrected')

    def test_visible_pending_ranges_and_unknown_during_disconnect(self):
        for i in range(4):
            self.observe(i+1, [segment(i)], i+1, start=START + i*MINUTE)
        result = self.collect()
        self.assertEqual(result['pending_sessions'], 1)
        status = history(self.sync.service)
        self.assertEqual(status['pending_sessions'], 1)
        self.assertEqual(status['pending_ranges'][0]['from_ms'], START)
        self.assertNotIn('synthetic', str(status))
        self.offline = True
        self.assertFalse(self.sync.collect(force=True)['ok'])
        status = history(self.sync.service)
        self.assertTrue(status['inventory_stale'])
        self.assertEqual(status['pending_sessions'], 1)
        self.offline = False
        self.collect()
        status = history(self.sync.service)
        self.assertFalse(status['inventory_stale'])
        self.assertEqual((status['pending_sessions'], status['total']), (0, 4))
        first=self.sync.service.status(limit=2)['preserved_history']
        second=self.sync.service.status(limit=2,offset=first['next_offset'])['preserved_history']
        self.assertEqual(len(set(r['capture_id'] for r in first['items']+second['items'])),4)
        self.assertIsNone(second['next_offset'])
        self.assertEqual(first['source_unobserved'],'unknown')
        self.assertEqual(first['items'][0]['retained']['segments'],1)
        self.assertFalse(first['items'][0]['retained']['complete'])
        with self.assertRaisesRegex(CaptureError,'pagination_requires_list'):
            self.sync.service.status(first['items'][0]['capture_id'],offset=2)

    def test_old_index_upgrade_and_interrupted_phone_import_are_bounded(self):
        self.observe(1,[segment(0)],1)
        self.collect()
        first=history(self.sync.service)['items'][0]
        # Simulate the pre-inventory schema in this temporary synthetic DB only.
        with self.sync.service._db() as db:
            db.execute('DROP TABLE preserved_inventory')
            db.execute('DROP TABLE preserved_observations')
        old=history(self.sync.service)
        self.assertTrue(old['inventory_stale'])
        self.assertIsNone(old['items'][0]['retained'])
        self.reboot()
        self.assertEqual(self.collect()['imported'],0)
        self.assertEqual(history(self.sync.service)['items'][0]['capture_id'],first['capture_id'])
        for i in (1,2):
            self.observe(i+1,[segment(i)],i+1,start=START+i*MINUTE)
        def changing(route,query,timeout):
            page=self.read_phone(route,query,timeout)
            if query['view']=='session' and page['session_started_ms']==START+2*MINUTE:
                page['revision']+=1
            return page
        self.sync.reader=changing
        failed=self.sync.collect(force=True)
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['imported'],1)
        self.assertEqual(history(self.sync.service)['pending_sessions'],1)
        self.sync.reader=self.read_phone
        self.assertEqual(self.collect()['imported'],1)
        self.assertEqual(history(self.sync.service)['total'],3)

    def test_unrelated_historical_gap_does_not_suppress_a_visible_retraction(self):
        self.observe(4,[segment(i) for i in range(4)],1)
        self.collect()
        self.phone.journal.note_gap('phone-caption-v1','activity_unavailable',as_of_ms=self.now)
        self.observe(5,[segment(0),segment(1),segment(3)],2)
        self.assertEqual(self.collect()['changed'],1)
        entry=history(self.sync.service)['items'][0]
        self.assertEqual(entry['retained']['segments'],3)
        self.assertIn('activity_unavailable',entry['retained']['gaps'])

    def test_expired_snapshot_cannot_silently_drop_retained_segments(self):
        self.observe(4,[segment(i) for i in range(4)],1)
        self.collect()
        cid=history(self.sync.service)['items'][0]['capture_id']
        with self.sync.service._journal(cid) as journal,journal.db:
            journal._drop_events(2)
        page=self.sync.service.read(cid,view='timeline',limit=1)
        self.observe(5,[segment(0),segment(1),segment(2,'revised'),segment(3)],2)
        self.collect()
        with self.assertRaisesRegex(CaptureError,'expired_timeline_cursor'):
            self.sync.service.read(cid,view='timeline',cursor=page['next_cursor'])
        current=self.sync.service.read(cid,view='timeline')
        self.assertEqual(len(current['segments']),4)

    def test_phone_retention_never_deletes_previous_archive(self):
        self.observe(2, [segment(0),segment(1)], 1)
        self.collect()
        self.phone.journal.max_segments = 1
        self.observe(3, [segment(2)], 2, lower=START + 2*MINUTE)
        self.collect()
        entry = history(self.sync.service)['items'][0]
        timeline = self.sync.service.read(entry['capture_id'], view="timeline")
        self.assertEqual([row['start_ms'] for row in timeline['segments']], [START+i*MINUTE for i in range(3)])
        self.assertIn('phone_history_pruned', timeline['gaps'])
