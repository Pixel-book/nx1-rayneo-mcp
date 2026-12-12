import json
import subprocess
import unittest
from unittest.mock import patch

import school_query_audit as audit


A = 'a' * 32
B = 'b' * 32
HASH = '0a' * 32
NOW = 1_800_000_000_000_050


def event(receipt, suffix, at=1, origin='nx1_module', tool='school_next_class'):
    src = ' origin=' + origin if origin else ''
    message = f'[2026-12-06 19:29:05 +0800] [302] [INFO] nx1 tool={tool} receipt={receipt}{src} {suffix}'
    return {'MESSAGE': message, '__REALTIME_TIMESTAMP': str(NOW - 40 + at)}


class AuditTest(unittest.TestCase):
    def collect(self, rows, *, minutes=None, receipt=None, coverage=True, exists=True):
        with patch.object(audit.time, 'time_ns', return_value=NOW * 1000):
            answers = [[{}] if exists else []]
            if minutes is not None:
                answers.append([{}] if coverage else [])
            answers.append(rows)
            with patch.object(audit, 'journal', side_effect=answers) as runner:
                report = audit.audit(minutes=minutes, receipt=receipt)
            return report, runner

    def test_joins_interleaved_receipts_independently_of_input_order(self):
        rows = [event(A, f'answer_sha256={HASH} result=ok', 34), event(B, 'result=error', 33),
                event(B, 'phase=received', 4), event(A, 'phase=received', 3),
                event(A, 'result=error', 7, origin=None), event(B, 'phase=received', 8, origin='chatgpt'),
                event(B, 'result=error', 9, tool='nx1_status')]
        report, runner = self.collect(rows, minutes=2)
        self.assertEqual((report['state'], report['complete']), ('matched', True))
        self.assertEqual([(r['query_receipt'], r['state']) for r in report['records']], [(A, 'ok'), (B, 'error')])
        self.assertEqual(report['records'][0]['received_at_utc'], audit.timestamp(NOW-37))
        self.assertEqual(report['records'][0]['result_at_utc'], audit.timestamp(NOW-6))
        self.assertEqual(report['records'][0]['answer_sha256'], HASH)
        self.assertNotIn('answer_sha256', report['records'][1])
        self.assertEqual(runner.call_count, 3)

    def test_receipt_looks_at_retained_journal_and_cannot_match_other_ids(self):
        report, runner = self.collect([event(B, 'phase=received'), event(B, 'result=error', 2),
                                       event(A, 'phase=received'), event(A, 'result=error', 2)], receipt=A)
        self.assertEqual(report['records'][0]['state'], 'error')
        self.assertEqual(len(report['records']), 1)
        self.assertEqual(runner.call_count, 2)
        opts = runner.call_args.args[0]
        self.assertFalse(any(option.startswith('--since') for option in opts))
        self.assertTrue(any(A in option for option in opts if option.startswith('--grep=')))

    def test_no_results_only_with_journal_coverage(self):
        report, _ = self.collect([], minutes=3)
        self.assertEqual((report['state'], report['records'], report['complete']), ('no_matches', [], True))
        for options, state in (({'exists': False}, 'journal_missing'), ({'coverage': False}, 'window_coverage_unconfirmed')):
            report, _ = self.collect([], minutes=3, **options)
            self.assertEqual((report['state'], report['complete']), (state, False))

    def test_entry_is_reported_only_when_consistent_on_both_lines(self):
        for entry in ('admin_text', 'host_uri', None):
            tag = f'entry={entry} ' if entry else ''
            rows = [event(A, tag+'phase=received'), event(A, tag+f'answer_sha256={HASH} result=ok', 2)]
            report, _ = self.collect(rows, receipt=A)
            self.assertTrue(report['complete'])
            self.assertEqual(report['records'][0]['entry'], entry or 'unreported')
        for first in ('admin_text', None):
            tag = f'entry={first} ' if first else ''
            rows = [event(A, tag+'phase=received'), event(A, 'entry=host_uri result=error', 2)]
            report, _ = self.collect(rows, receipt=A)
            self.assertFalse(report['complete'])
            self.assertEqual(report['state'], 'incomplete_pairs')
            self.assertEqual(report['records'][0]['state'], 'entry_conflict')
            self.assertEqual(set(report['records'][0]['entries_observed']), {first or 'unreported', 'host_uri'})
        bad, _ = self.collect([event(A, 'entry=private-value phase=received')], receipt=A)
        self.assertEqual(bad['state'], 'journal_format_invalid')
        self.assertNotIn('private-value', json.dumps(bad))

    def test_missing_or_reversed_phases_are_not_a_success(self):
        for rows, state in (([event(A, 'phase=received')], 'received_only'),
                            ([event(A, 'result=error')], 'result_only'),
                            ([event(A, 'result=error', 1), event(A, 'phase=received', 2)], 'invalid_sequence'),
                            ([event(A, 'phase=received')] * 2, 'ambiguous')):
            report, _ = self.collect(rows, receipt=A)
            self.assertEqual((report['state'], report['records'][0]['state']), ('incomplete_pairs', state))

    def test_bounded_capacity_and_malformed_logs_redacted(self):
        rows = [event(A, 'phase=received')] * (audit.LIMIT + 1)
        report, runner = self.collect(rows, minutes=1)
        self.assertEqual(report['state'], 'journal_truncated')
        self.assertIn('--lines=' + str(audit.LIMIT + 1), runner.call_args.args[0])
        for row in (event(A, 'result=ok'), event(A, 'owner-secret in chat'),
                    event(A, 'phase=received') | {'__REALTIME_TIMESTAMP': 'owner-secret'},
                    {'MESSAGE': None}):
            report, _ = self.collect([row], minutes=1)
            self.assertEqual(report['state'], 'journal_format_invalid')
            self.assertNotIn('owner-secret', json.dumps(report))

    def test_journalctl_errors_and_no_match_status(self):
        for rc, stderr, state in ((0, b'Hint: You are currently not seeing messages from other users', 'journal_permission_denied'),
                                  (1, b'No journal files were opened due to insufficient permissions.', 'journal_permission_denied'),
                                  (1, b'No journal files were found.', 'journal_missing'),
                                  (0, b'File truncated: private-directory', 'journal_incomplete'),
                                  (2, b'', 'journal_incomplete')):
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], rc, b'', stderr)), \
                 self.assertRaisesRegex(audit.JournalError, '^' + state + '$'):
                audit.journal([], grep=True)
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, b'', b'')) as run:
            self.assertEqual(audit.journal([], grep=True), [])
            self.assertIn('_SYSTEMD_UNIT='+audit.UNIT,run.call_args.args[0])
            self.assertIn('_TRANSPORT=stdout',run.call_args.args[0])
            self.assertNotIn('sudo',run.call_args.args[0])
            with self.assertRaises(audit.JournalError):
                audit.journal([])
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('journalctl', 20)):
            self.assertEqual(audit.audit(receipt=A)['state'], 'journal_timeout')

    def test_only_valid_bounded_selectors_reach_journal(self):
        with patch.object(audit, 'journal', side_effect=AssertionError('unexpected read')):
            for args in ({}, {'minutes': 0}, {'minutes': 1441}, {'minutes': True}, {'minutes': 1, 'receipt': A},
                         {'receipt': '../private'}, {'receipt': A.upper()}, {'receipt': A+'0'}):
                with self.assertRaises(ValueError):
                    audit.audit(**args)


if __name__ == '__main__':
    unittest.main()
