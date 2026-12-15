import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from capture_preserved import PreservedCaptureSync
from diagnostic_collect import DiagnosticCollector
from lifelog_journal import LifelogService
import collector_ready as ready


def offline(*args, **kwargs):
    raise ConnectionRefusedError()


class CollectorReady(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.at = time.time_ns() // 1_000_000
        self.enterContext(patch.dict(os.environ, {key: str(self.root / folder)
                          for key, folder, _ in ready.SOURCES.values()}))
        self.ss = self.enterContext(patch.object(ready.subprocess, 'run'))
        self.ss.return_value = subprocess.CompletedProcess([], 0, b'', b'')
        self.hint = self.enterContext(patch('gateway._wake_tunnel'))

    def check(self, job, status=0, *, offset=60000):
        with patch.object(time, 'time_ns', return_value=(self.at + offset) * 1_000_000):
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(ready.main(job, self.root), status)
        if status == ready.WAIT:
            self.assertEqual(json.loads(log.getvalue()), dict(state='waiting_for_device',
                collector=job, synced=False, retryable=True, last_attempt_at_ms=self.at))
        else:
            self.assertEqual(log.getvalue(), '')

    def failed(self):
        def fixture(cls, job):
            return cls(self.root / job, reader=offline, clock=lambda: self.at)
        self.caption = fixture(PreservedCaptureSync, 'captures')
        self.diag = fixture(DiagnosticCollector, 'diagnostics')
        self.life = fixture(LifelogService, 'lifelog')
        for call in (self.caption.collect, self.diag.collect, self.life.refresh):
            self.assertFalse(call()['ok'])

    def test_first_failure_persisted_then_wait_without_advancing_or_closing_gaps(self):
        for job in ready.SOURCES:
            self.check(job)
        self.ss.assert_not_called()
        self.failed()
        for job in ready.SOURCES:
            self.check(job, ready.WAIT)
            self.check(job, ready.WAIT, offset=ready.FULL_RETRY_MS - 1)
            self.check(job, offset=ready.FULL_RETRY_MS)
            self.check(job, offset=-1)
        self.assertEqual(self.ss.call_count, 6)
        self.assertEqual(self.hint.call_count, 6)
        with self.diag.db() as db:
            self.assertEqual(self.diag.get(db, 'outage')['occurrences'], 1)
        with self.life._db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM gaps WHERE end_ms IS NULL').fetchone()[0], 1)

    def test_listener_comes_back_or_listener_check_unavailable(self):
        self.failed()
        with patch('gateway.ARC_PORT', 40701), patch('gateway.RECORDS_PORT', 40703):
            for rc, out, err in [(0, b'LISTEN', b''), (0, b'', b'denied'), (1, b'', b'')]:
                self.ss.return_value = subprocess.CompletedProcess([], rc, out, err)
                for job in ready.SOURCES:
                    self.check(job)
            self.assertEqual(self.ss.call_args.args[0][-1], '( sport = :40701 or sport = :40703 )')
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired('ss', 1.5)):
            self.ss.side_effect = failure
            self.check('lifelog')
        self.hint.assert_not_called()

    def test_lease_identity_authorization_and_maintenance_are_not_offline(self):
        self.failed()
        with self.caption.service._db() as db:
            db.execute('UPDATE preserved_sync SET identity_blocked=1')
            db.commit()
        self.check('captions')
        with self.life._db() as db:
            db.execute("UPDATE lease SET token='busy'")
        self.check('lifelog')
        with self.life._db() as db:
            db.execute('UPDATE lease SET token=NULL')
            db.execute('UPDATE gaps SET end_ms=?', (self.at,))
        self.check('lifelog')
        for key, value in (('enabled', False), ('last_error', 'diagnostics_authorization_rejected'),
                           ('last_prune_error', 'diagnostics_prune_failed'), ('outage', {})):
            with self.diag.db() as db:
                old = self.diag.get(db, key)
                self.diag.set(db, key, value)
            self.check('diagnostics')
            with self.diag.db() as db:
                self.diag.set(db, key, old)
        self.ss.assert_not_called()

    def test_malformed_storage_runs_original_command_and_never_creates_missing_database(self):
        for job, (_, folder, name) in ready.SOURCES.items():
            root = self.root / folder
            root.mkdir()
            path = root / name
            self.check(job)
            self.assertFalse(path.exists())
            path.write_bytes(b'damaged')
            self.check(job)
            self.assertEqual(path.read_bytes(), b'damaged')
        self.ss.assert_not_called()


if __name__ == '__main__':
    unittest.main()
