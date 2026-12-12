# SPDX-License-Identifier: Apache-2.0
"""Offline business-cache and cursor regression tests. All titles are synthetic."""

from io import BytesIO
from pathlib import Path
import sqlite3
import struct
import sys
from tempfile import TemporaryDirectory
import time
import types
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rayneo_todo_cache as cache
import rayneo_todo_feed as feed


def enc(value):
    if value is None:
        return bytes([0])
    if type(value) is bool:
        return bytes([3, value])
    if type(value) is int:
        return bytes([1]) + struct.pack('<d', value)
    if isinstance(value, str):
        b = value.encode()
        return bytes([4]) + struct.pack('<I', len(b)) + b
    if isinstance(value, list):
        return bytes([10]) + struct.pack('<I', len(value)) + b''.join(map(enc, value))
    return bytes([11]) + struct.pack('<I', len(value)) + b''.join(enc(k) + enc(v) for k, v in value.items())


def frame(account, value, *, path='tasks'):
    key = ('https://xr-api-p.rayneo.cn/action/api/v2/' + path + '?accountId=' + account + '&sources=rayneoTasks').encode()
    body = bytes([1, len(key)]) + key + value
    front = struct.pack('<I', len(body) + 8) + body
    return front + struct.pack('<I', zlib.crc32(front))


def row(key, title='买纸', origin='voiceAssistant', completed=False):
    return {'id': key, 'content': title, 'sourceType': origin, 'source': 'rayneoTasks',
            'completed': completed, 'completedTask': completed, 'createTime': '2026-12-06T08:00:00+08:00',
            'updateTime': '2026-12-06T08:00:03+08:00'}


def envelope(entries):
    pending = [r for r in entries if not r['completed']]
    done = [r for r in entries if r['completed']]
    return {'createdAt': '2026-12-06T09:00:00+08:00', 'expireAt': '2026-12-09T09:00:00+08:00',
            'response': {'code': 0, 'data': {'pending': pending, 'pendingCount': len(pending),
                                            'completed': done, 'completedCount': len(done)}}}


def snap(*entries):
    return dict(cache.project(envelope(entries), '77'), expired=False)


EMPTY = {'by_id': {}, 'pending': False}
# Captured from the pre-quarantine feed for the synthetic one-row Hive fixture.
LEGACY_CURSOR = {
    'profile_key': 'a09a2a4952853727e243ee6760dced5733f697c6e83d5d3ff03d52d8885e9c8e',
    'snapshot_revision': 'b0d859dda2c530a9ba86cee017824de98e00051fabba2ceb33b5b02ff71b15c1',
    'observed_at_ms': 1796518800000, 'started_at_ms': 1796515198500,
    'versions': {'1': '4688d3d8f4b1b877de9accc56e440f05ec2074bcced8b007f6e2c97a4894d632'},
}


class CacheTest(unittest.TestCase):
    def test_latest_scoped_record_only(self):
        data = (frame('77', b'unknown adapter', path='other') + frame('77', enc(envelope([row('9')])))
                + frame('88', enc(envelope([row('20')]))) + frame('77', enc(envelope([row('10')]))))
        projected = cache.project(cache.latest_frame(BytesIO(data), len(data), '77'), '77')
        self.assertEqual([r['native_id'] for r in projected['rows']], ['10'])
        self.assertEqual(projected['rows'][0]['native_status'], 'open')

    def test_torn_checksum_and_tombstone(self):
        data = frame('77', enc(envelope([row('9')])))
        for bad in (data[:-1], data[:-1] + bytes([data[-1] ^ 128]), data + frame('77', b'')):
            with self.assertRaises(cache.TodoCacheUnavailable):
                cache.latest_frame(BytesIO(bad), len(bad), '77')

    def test_duplicate_count_and_status(self):
        for values in ([row('9'), row('9')], [dict(row('9'), completedTask=True)]):
            with self.assertRaises(cache.TodoCacheUnavailable):
                cache.project(envelope(values), '77')
        value = envelope([row('9')])
        value['response']['data']['completedCount'] = 9
        with self.assertRaises(cache.TodoCacheUnavailable):
            cache.project(value, '77')

    def test_due_date_requires_explicit_instant_or_explicit_null(self):
        ms = 946684800123  # 2000-01-01 00:00:00.123 UTC
        for value in ('2000-01-01T00:00:00.123Z', '2000-01-01T08:00:00.123000+08:00',
                      '1999-12-31T18:30:00.123000000-0530', '2000-01-01 08:00:00.123+08'):
            self.assertEqual(cache.native_due_fields({'dueDate':value,'dueTimeZone':'Asia/Shanghai'}),
                             {'native_due_state':'set','native_due_ms':ms})
        self.assertEqual(cache.native_due_fields({'dueDate':None}), {'native_due_state':'unset'})
        sources = [{}, {'dueTimeZone':'UTC'}, {'dueDate':946684800}, {'dueDate':946684800000},
                   {'dueDate':'今天八点'}, {'dueDate':'2000-01-01'}, {'dueDate':''}, {'dueDate':True},
                   {'dueDate':'2000-01-01T00:00:00'}, {'dueDate':'2000-01-01T00:00:00','dueTimeZone':'not-a-zone'},
                   {'dueDate':'2000-01-01T00:00Z'}, {'dueDate':'2000-01-01T24:00:00Z'},
                   {'dueDate':'2000-02-30T00:00:00Z'}, {'dueDate':'2000-01-01T00:00:00+08:60'},
                   {'dueDate':'2000-01-01T00:00:00-00:00'}, {'dueDate':'2000-01-01T00:00:00.123456Z'},
                   {'dueDate':'2000-01-01T00:00:00','dueTimeZone':'../outside'}]
        for fields in sources:
            with self.subTest(fields=fields):
                self.assertEqual(cache.native_due_fields({**row('1'), **fields}), {'native_due_state':'unknown'})

    def test_local_due_uses_explicit_iana_zone_and_rejects_gap_and_fold(self):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        name = 'America/New_York'
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError:
            self.skipTest('machine has no IANA zone database')
        self.assertEqual(cache.native_due_fields({'dueDate':'2000-01-01T00:00:00','dueTimeZone':name}),
                         {'native_due_state':'set','native_due_ms':946702800000})
        for value in ('2024-11-03T01:30:00', '2024-03-10T02:30:00'):
            self.assertEqual(cache.native_due_fields({'dueDate':value,'dueTimeZone':name}), {'native_due_state':'unknown'})


class FeedTest(unittest.TestCase):
    def setUp(self):
        self.first = snap(row('1'))
        self.start = self.first['rows'][0]['created_at_ms'] - 1500
        self.cursor = feed.delta(self.first, None, self.start, EMPTY)['cursor']

    def test_baseline_has_no_titles_or_backfill(self):
        result = feed.delta(snap(row('1'), row('2', origin='aiSuggest')), None, self.start, EMPTY)
        self.assertEqual(result['state'], 'baseline')
        self.assertEqual(result['changes'], [])
        self.assertEqual(set(result['cursor']['versions']), {'1'})
        self.assertNotIn('买纸', str(result['cursor']))

    def test_new_voice_and_manual_only(self):
        second = snap(row('1'), row('2'), row('3', origin='manual'), row('4', origin='aiSuggest'),
                      row('5', origin='systemPreset'), row('6', origin='unknownOrigin'),
                      dict(row('7'), createTime='2026-12-05T09:00:00+08:00'))
        result = feed.delta(second, self.cursor, self.start + 7000, EMPTY)
        self.assertEqual([(r['kind'], r['native_id']) for r in result['changes']], [('created', '2'), ('created', '3')])
        self.assertEqual(feed.delta(second, result['cursor'], self.start + 9000, EMPTY)['state'], 'unchanged')

    def test_rename_done_reopen_no_deletion(self):
        cursor = self.cursor
        for title, done in (('买菜', False), ('买菜', True), ('买纸', False)):
            result = feed.delta(snap(row('1', title, completed=done)), cursor, self.start, EMPTY)
            self.assertEqual(len(result['changes']), 1)
            change = result['changes'][0]
            self.assertEqual((change['kind'], change['title'], change['native_status']),
                             ('updated', title, 'done' if done else 'open'))
            cursor = result['cursor']
        self.assertEqual(feed.delta(snap(), cursor, self.start, EMPTY)['changes'], [])

    def test_legacy_cursor_allows_voice_and_bound_ids_while_new_manual_waits(self):
        self.assertEqual(feed.check_request({'cursor':LEGACY_CURSOR,'wait_seconds':0}), (LEGACY_CURSOR, 0))
        second = snap(row('1', completed=True), row('2', origin='manual'), row('3'), row('4', origin='manual'),
                      dict(row('5', origin='manual'), createTime='2026-12-04T08:00:00+08:00'))
        pending = {'pending': True, 'by_id': {'4': '[NX1-0123456789]'}}
        page = feed.delta(second, LEGACY_CURSOR, self.start, pending)
        self.assertEqual([(r['native_id'], r['kind'], r['reference']) for r in page['changes']],
                         [('1', 'updated', None), ('3', 'created', None), ('4', 'created', '[NX1-0123456789]')])
        self.assertTrue(page['pending_manual_write'])
        self.assertEqual(set(page['cursor']['versions']), {'1','3','4','5'})
        held = feed.delta(second, page['cursor'], self.start, pending)
        self.assertEqual((held['state'], held['changes'], held['cursor']), ('pending_write', [], page['cursor']))
        for reference in (None, '[NX1-1234567890]'):
            bindings = dict(pending['by_id'])
            if reference:
                bindings['2'] = reference
            # The same Hive snapshot unblocks on a binding change alone.
            ready = feed.delta(second, held['cursor'], self.start, {'by_id': bindings, 'pending': False})
            self.assertEqual([(r['native_id'], r['kind'], r['reference']) for r in ready['changes']],
                             [('2', 'created', reference)])
            self.assertEqual(feed.delta(second, ready['cursor'], self.start, EMPTY)['changes'], [])

    def test_due_rollout_rebaselines_existing_ids_but_preserves_concurrent_edits_and_creates(self):
        baseline = dict(row('1'), dueDate='2000-01-01T12:00:00Z')
        page = feed.delta(snap(baseline), LEGACY_CURSOR, self.start, EMPTY)
        self.assertEqual((page['state'],page['changes']), ('unchanged', []))
        self.assertEqual(set(page['cursor']), set(LEGACY_CURSOR))
        self.assertNotEqual(page['cursor']['versions']['1'], LEGACY_CURSOR['versions']['1'])
        for new in (dict(baseline, content='已改名'), dict(baseline, completed=True, completedTask=True)):
            concurrent = feed.delta(snap(new, row('2')), LEGACY_CURSOR, self.start, EMPTY)
            self.assertEqual([(c['native_id'],c['kind']) for c in concurrent['changes']], [('1','updated'),('2','created')])
        retry = feed.delta(snap(baseline), page['cursor'], self.start, EMPTY)
        self.assertEqual((retry['state'],retry['cursor']), ('unchanged',page['cursor']))

    def test_synthetic_hive_due_change_and_clear_reach_exact_row_read(self):
        # This is a locally constructed Hive response, not an observation of a timed task on the glasses.
        def projected(fields):
            body = frame('77', enc(envelope([dict(row('1'), **fields)])))
            return dict(cache.project(cache.latest_frame(BytesIO(body), len(body), '77'), '77'), expired=False)
        baseline = projected({'dueDate':None})
        cursor = feed.delta(baseline, None, self.start, EMPTY)['cursor']
        bindings = types.SimpleNamespace(outbound_todo_state=lambda _: EMPTY)
        for fields, state, ms in (({'dueDate':'2000-01-01T00:00:00Z'}, 'set', 946684800000),
                                  ({'dueDate':'2000-01-01T00:00:01Z'}, 'set', 946684801000),
                                  ({'dueDate':'明早'}, 'unknown', None), ({'dueDate':None}, 'unset', None)):
            latest = projected(fields)
            page = feed.delta(latest, cursor, self.start, EMPTY)
            self.assertEqual(len(page['changes']), 1)
            changed = page['changes'][0]
            self.assertEqual((changed['kind'], changed['native_due_state']), ('updated', state))
            self.assertEqual('native_due_ms' in changed, ms is not None)
            with patch.dict(sys.modules, plain_todo=bindings), patch.object(feed, 'read_native_todos', return_value=latest):
                exact = feed.todo_native_row(cursor['profile_key'], '1')
            self.assertEqual((exact['native_due_state'], exact.get('native_due_ms')), (state, ms))
            self.assertEqual('native_due_ms' in exact, ms is not None)
            cursor = page['cursor']
            self.assertEqual(feed.delta(latest, cursor, self.start, EMPTY)['changes'], [])
        utc = projected({'dueDate':'2000-01-01T00:00:00Z'})
        same = projected({'dueDate':'2000-01-01T08:00:00+08:00','dueTimeZone':'Asia/Shanghai'})
        start_cursor = feed.delta(utc, None, self.start, EMPTY)['cursor']
        self.assertEqual(feed.delta(same, start_cursor, self.start, EMPTY)['cursor'], start_cursor)

    def test_baseline_with_unresolved_creation_never_backfills(self):
        items = snap(row('1'), row('2', origin='manual'))
        page = feed.delta(items, None, self.start, {'pending':True, 'by_id':{}})
        self.assertEqual((page['state'],page['changes'],set(page['cursor']['versions'])), ('baseline', [], {'1','2'}))
        self.assertEqual(feed.delta(items, page['cursor'], self.start, EMPTY)['changes'], [])

    def test_profile_and_cache_validity(self):
        for substitute in ({'profile_key': 'a'*64}, {'expired': True}, {'complete': False}, {'observed_at_ms': 1}):
            with self.assertRaises(cache.TodoCacheUnavailable):
                feed.delta(dict(self.first, **substitute), self.cursor, self.start, EMPTY)

    def test_bad_cursor_and_request_parameters(self):
        self.assertEqual(feed.check_request({'cursor': self.cursor, 'wait_seconds':300}), (self.cursor, 300))
        for field, val in [('wait_seconds', True), ('wait_seconds',301), ('cursor',{}),
                           ('cursor',dict(self.cursor, versions={'0': 'a'*64}))]:
            with self.assertRaises(ValueError):
                feed.check_request({**{'cursor':self.cursor,'wait_seconds':1},field:val})

    def test_holding_open_blocks_on_watch_then_returns_same_cursor(self):
        bindings = types.SimpleNamespace(outbound_todo_state=lambda _: EMPTY, DB_PATH=Path('test.sqlite'))
        with patch.dict(sys.modules, plain_todo=bindings), patch.object(feed, 'read_native_todos', return_value=self.first) as read, \
                patch.object(feed, 'cache_location', return_value=(Path('test'), '77')), patch.object(feed, 'CacheWatch') as watch:
            watch.return_value.wait.return_value = False
            result = feed.todo_changes({'cursor': self.cursor, 'wait_seconds': 300})
            self.assertEqual(result['state'], 'unchanged')
            self.assertEqual(read.call_count, 1)
            watch.return_value.wait.assert_called_once()
            watch.return_value.close.assert_called_once()

    def test_exact_row_rechecks_profile_origin_and_binding(self):
        current = snap(row('1'), row('2', origin='aiSuggest'), row('4', origin='manual'), row('5', origin='manual'))
        bindings = types.SimpleNamespace(outbound_todo_state=lambda _: {'pending':True,'by_id':{'4':'[NX1-0123456789]'}})
        with patch.dict(sys.modules, plain_todo=bindings), patch.object(feed, 'read_native_todos', return_value=current):
            self.assertEqual(feed.todo_native_row(current['profile_key'], '1')['native_status'], 'open')
            self.assertIsNone(feed.todo_native_row(current['profile_key'], '2'))
            self.assertIsNone(feed.todo_native_row(current['profile_key'], '3'))
            self.assertEqual(feed.todo_native_row(current['profile_key'], '4')['reference'], '[NX1-0123456789]')
            with self.assertRaisesRegex(cache.TodoCacheUnavailable, 'rayneo_todo_pending_write'):
                feed.todo_native_row(current['profile_key'], '5')
            with self.assertRaises(cache.TodoCacheUnavailable):
                feed.todo_native_row('b'*64,'1')

    def test_one_read_returns_safe_events_with_real_unresolved_sqlite_row(self):
        import plain_todo
        with TemporaryDirectory() as folder, patch.object(plain_todo, 'DB_PATH', Path(folder) / 'bindings.sqlite'):
            with plain_todo.database() as db:
                plain_todo.reserve(db, '[NX1-9876543210]', self.cursor['profile_key'])
            latest = snap(row('1'), row('2', origin='manual'), row('3'))
            with patch.object(feed, 'read_native_todos', return_value=latest) as read:
                page = feed.todo_changes({'cursor':LEGACY_CURSOR, 'wait_seconds':0})
                read.assert_called_once()
                self.assertEqual([r['native_id'] for r in page['changes']], ['3'])
                self.assertNotIn('2', page['cursor']['versions'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux inotify')
    def test_sqlite_commit_wakes_existing_request_without_a_hive_write(self):
        import plain_todo
        with TemporaryDirectory() as folder:
            hive = Path(folder) / 'cache' / 'test.hive'
            hive.parent.mkdir()
            hive.touch()
            binding_db = Path(folder) / 'bindings.sqlite'
            latest = snap(row('1'), row('2', origin='manual'))
            profile = latest['profile_key']
            with patch.object(plain_todo, 'DB_PATH', binding_db):
                ref = '[NX1-9876543210]'
                with plain_todo.database() as db:
                    plain_todo.reserve(db, ref, profile)
                before = feed.delta(latest, LEGACY_CURSOR, self.start, plain_todo.outbound_todo_state(profile))['cursor']
                wait_for_kernel_event = feed.CacheWatch.wait
                def bind_then_wait(watcher, deadline):
                    # A normal read must not generate a binding wakeup.
                    self.assertFalse(wait_for_kernel_event(watcher, time.monotonic()+0.03))
                    with sqlite3.connect(binding_db) as db:
                        db.execute('UPDATE native_binding SET native_id=? WHERE reference=?', ('2',ref))
                    self.assertTrue(wait_for_kernel_event(watcher, deadline))
                    return True
                with patch.object(feed, 'read_native_todos', return_value=latest) as read, \
                        patch.object(feed, 'cache_location', return_value=(hive,'77')), \
                        patch.object(feed.CacheWatch, 'wait', bind_then_wait):
                    page = feed.todo_changes({'cursor': before, 'wait_seconds': 2})
                self.assertEqual(read.call_count, 2)
                self.assertEqual([(r['native_id'], r['reference']) for r in page['changes']], [('2',ref)])


if __name__ == '__main__':
    unittest.main()
