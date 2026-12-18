"""Synthetic slow transport, overlapping watermarks and atomic reconciliation."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lifelog_journal import LifelogError, LifelogService
from test_lifelog_journal import NOW, envelope, segment


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'private'
        self.clock = NOW
        self.service = LifelogService(self.root, reader=lambda *a, **kw: envelope([segment()]),
                                      clock=lambda: self.clock)
        self.assertTrue(self.service.refresh()['ok'])
        self.clock += 601000
        self.increment = envelope([segment(1, NOW + 100)], as_of=self.clock)
        self.calls = []
        self.service.reader = self.read_device
        self.full = envelope([segment(), segment(1, NOW + 100), segment(2)], as_of=self.clock)
        self.fail = None
        self.elapsed = 0

    def read_device(self, path, query, *, timeout):
        self.calls.append(query)
        self.elapsed += 0.31
        if 'after_updated_ms' in query:
            return self.increment
        if self.fail is not None and query['offset']:
            raise self.fail
        start = query['offset']
        rows = self.full['segments'][start:start + query['limit']]
        end = start + len(rows)
        more = end < self.full['total']
        return dict(self.full, offset=start, count=len(rows), segments=rows, has_more=more,
                    next_offset=end if more else None)

    def test_large_source_finishes_within_poll_budget_and_keeps_inclusive_increment(self):
        self.make_full(1464)
        with patch('lifelog_journal.time.monotonic', side_effect=lambda: self.elapsed):
            result = self.service.refresh()
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.calls[0]['after_updated_ms'], NOW - 1000)
        self.assertLessEqual(len(self.calls), 16)
        self.assertEqual(result['stored'], 1464)
        self.assertEqual(result['changed'], 1463)
        self.assertTrue(all(q['snapshot_id'] == self.full['snapshot_id'] for q in self.calls[2:]))

    def make_full(self, total=201):
        self.full = envelope([segment(i) if i != 1 else segment(1, NOW + 100)
                              for i in range(total)], as_of=self.clock)

    def test_slow_second_page_preserves_increment_restarts_backoff_then_catches_up(self):
        self.make_full()
        self.fail = TimeoutError('sensitive transport detail')
        result = self.service.refresh()
        self.assertTrue(result['ok'])
        self.assertEqual((result['stored'], result['changed']), (2, 1))
        self.assertNotIn('sensitive', repr(result))
        error = result['full_refresh_error']
        self.assertEqual(error['code'], 'lifelog_full_transport_timeout')
        self.assertGreater(error['retry_at_ms'], self.clock)
        self.service = LifelogService(self.root, reader=self.read_device, clock=lambda: self.clock)
        self.calls.clear()
        self.clock += 61000
        delayed = self.service.refresh()
        self.assertEqual(delayed['full_refresh_error'], error)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]['after_updated_ms'], NOW + 100)
        self.assertEqual(delayed['changed'], 0)
        cached = self.service.read()
        self.assertFalse(cached['stale'])
        self.assertEqual(cached['coverage']['gaps'], [])
        self.assertEqual(cached['coverage']['full_refresh_error'], error)
        self.assertEqual(cached['coverage']['last_full_at_ms'], NOW)
        self.fail = None
        self.clock = error['retry_at_ms']
        recovered = self.service.refresh()
        self.assertEqual((recovered['stored'], recovered['changed']), (201, 199))
        self.assertNotIn('full_refresh_error', recovered)
        coverage = self.service.read()['coverage']
        self.assertEqual(coverage['last_full_at_ms'], self.clock)
        self.assertIsNone(coverage['full_refresh_error'])

    def test_interactive_reads_do_not_wait_for_due_full_scan(self):
        data = self.service.read()
        self.assertTrue(data['identity_current_verified'])
        self.assertEqual(len(self.calls), 1)
        self.assertIn('after_updated_ms', self.calls[0])
        self.assertEqual(data['coverage']['last_full_at_ms'], NOW)
        self.service.refresh()
        self.assertNotIn('after_updated_ms', self.calls[-1])

    def test_deadline_and_snapshot_race_preserve_only_verified_increment(self):
        self.make_full()
        self.service.refresh_seconds = 0.5
        with patch('lifelog_journal.time.monotonic', side_effect=lambda: self.elapsed):
            result = self.service.refresh()
        self.assertTrue(result['ok'])
        self.assertEqual(result['stored'], 2)
        self.assertEqual(result['full_refresh_error']['code'], 'lifelog_collection_timeout')
        self.service.refresh_seconds = 20
        self.clock = result['full_refresh_error']['retry_at_ms']
        self.fail = LifelogError('lifelog_snapshot_changed', 409)
        retried = self.service.refresh()
        self.assertEqual(retried['full_refresh_error']['code'], 'lifelog_snapshot_changed')
        self.assertEqual(retried['stored'], 2)

    def test_auth_failure_on_optional_scan_still_blocks_cached_reads(self):
        self.make_full()
        self.fail = LifelogError('lifelog_account_changed', 409)
        result = self.service.refresh()
        self.assertFalse(result['ok'])
        self.assertEqual(result['error'], 'lifelog_account_changed')
        self.service.reader = lambda *a, **k: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaisesRegex(LifelogError, 'lifelog_source_identity_changed'):
            self.service.read()

    def test_incomplete_increment_opens_gap_skips_audit_and_preserves_watermark(self):
        def interrupted(path, query, **kw):
            self.calls.append(query)
            if query['offset']:
                raise TimeoutError()
            return dict(self.increment, total=2, has_more=True, next_offset=1)

        self.service.reader = interrupted
        failed = self.service.refresh()
        self.assertFalse(failed['ok'])
        self.assertTrue(all('after_updated_ms' in q for q in self.calls))
        with self.service._db() as db:
            self.assertEqual(self.service._get(db, 'watermark'), NOW - 1000)
            self.assertEqual(db.execute('SELECT count(*) FROM segments').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM gaps WHERE end_ms IS NULL').fetchone()[0], 1)
        self.service.reader = self.read_device
        self.clock += 60000
        self.assertTrue(self.service.refresh()['ok'])
        self.assertEqual(self.service.read()['coverage']['gaps'][0]['end_ms'], self.clock)

    def test_byte_limit_retries_same_offset_and_snapshot_at_smaller_size(self):
        self.make_full()
        attempts = []

        def limited(path, query, **kw):
            if 'after_updated_ms' not in query:
                attempts.append(query)
                if query['offset'] == 100 and query['limit'] > 20:
                    raise RuntimeError('result_too_large')
            return self.read_device(path, query, **kw)

        self.service.reader = limited
        result = self.service.refresh()
        self.assertEqual(result['stored'], 201)
        self.assertEqual(attempts[2], dict(attempts[1], limit=20))
        self.assertEqual(attempts[3]['offset'], 120)

    def test_cold_start_and_large_increment_both_expand_when_needed(self):
        self.make_full(1464)
        with patch('lifelog_journal.time.monotonic', side_effect=lambda: self.elapsed):
            cold = LifelogService(self.root.parent / 'new', self.read_device, clock=lambda: self.clock)
            self.assertEqual(cold.refresh()['stored'], 1464)
        self.assertLessEqual(len(self.calls), 16)
        self.assertEqual(self.calls[0]['limit'], 20)
        self.assertEqual(self.calls[1]['limit'], 100)

        def delta(path, query, **kw):
            self.assertEqual(query['after_updated_ms'], NOW - 1000)
            return self.read_device(path, {k: v for k, v in query.items() if k != 'after_updated_ms'}, **kw)

        self.calls.clear()
        self.service.reader = delta
        with patch('lifelog_journal.time.monotonic', side_effect=lambda: self.elapsed):
            self.assertEqual(self.service.read()['total'], 1464)
        self.assertLessEqual(len(self.calls), 16)
