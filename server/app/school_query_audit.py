"""Read the NX1 gateway's device-only course receipts from the local system journal."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import time


UNIT = os.environ.get('NX1_GATEWAY_UNIT', 'android-device-mcp.service')
RECEIPT = r'[0-9a-f]{32}'
LIMIT = 256
AUDIT = re.compile(
    r'(?:\[[0-9 :+T.,-]+\] \[\d+\] \[INFO\] )?nx1 tool=school_next_class '
    rf'receipt=(?P<receipt>{RECEIPT}) origin=nx1_module (?:entry=(?P<entry>admin_text|host_uri) )?'
    r'(?:phase=(?P<received>received)|answer_sha256=(?P<digest>[0-9a-f]{64}) result=ok|(?P<error>result=error))'
)


class JournalError(Exception):
    pass


def journal(options, *, grep=False):
    args = ['journalctl', '--system', '--no-pager', '--output=json',
            '_SYSTEMD_UNIT=' + UNIT, '_TRANSPORT=stdout', *options]
    try:
        proc = subprocess.run(args, capture_output=True, timeout=20, env={**os.environ, 'LC_ALL': 'C'})
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired) as exc:
        code = ('journalctl_missing' if isinstance(exc, FileNotFoundError) else
                'journal_permission_denied' if isinstance(exc, PermissionError) else 'journal_timeout')
        raise JournalError(code) from exc
    except OSError as exc:
        raise JournalError('journal_unavailable') from exc
    notice = proc.stderr.lower()
    if any(part in notice for part in (b'permission denied', b'insufficient permissions', b'not seeing messages')):
        raise JournalError('journal_permission_denied')
    if b'no journal files' in notice:
        raise JournalError('journal_missing')
    if notice.strip() or (proc.returncode and not (grep and proc.returncode == 1 and not proc.stdout.strip())):
        raise JournalError('journal_incomplete')
    try:
        rows = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    except (ValueError, UnicodeError) as exc:
        raise JournalError('journal_format_invalid') from exc
    if any(not isinstance(row, dict) for row in rows):
        raise JournalError('journal_format_invalid')
    return rows


def timestamp(us):
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=us)).isoformat(timespec='microseconds')


def boundary(us):
    return f'@{us // 1_000_000}.{us % 1_000_000:06d}'


def pair(receipt, events):
    received = sorted(t for t, phase, _, entry in events if phase == 'received')
    results = sorted((t, phase, digest) for t, phase, digest, entry in events if phase != 'received')
    entries = {entry for _, _, _, entry in events}
    row = {'query_receipt': receipt}
    if len(entries) != 1:
        return dict(row, state='entry_conflict', entries_observed=sorted(entries))
    row['entry'] = entries.pop()
    if len(received) > 1 or len(results) > 1:
        return dict(row, state='ambiguous', received_count=len(received), result_count=len(results))
    if received:
        row['received_at_utc'] = timestamp(received[0])
    if not results:
        return dict(row, state='received_only')
    end, outcome, digest = results[0]
    row['result_at_utc'] = timestamp(end)
    row['result'] = outcome
    if digest:
        row['answer_sha256'] = digest
    if not received:
        return dict(row, state='result_only')
    if end < received[0]:
        return dict(row, state='invalid_sequence')
    return dict(row, state=outcome)


def audit(*, minutes=None, receipt=None):
    if (minutes is None) == (receipt is None):
        raise ValueError('select_minutes_or_receipt')
    if minutes is not None and (type(minutes) is not int or not 1 <= minutes <= 1440):
        raise ValueError('invalid_minutes')
    if receipt is not None and (not isinstance(receipt, str) or not re.fullmatch(RECEIPT, receipt)):
        raise ValueError('invalid_receipt')
    end = time.time_ns() // 1000
    start = end - minutes * 60_000_000 if minutes is not None else None
    report = {'tool': 'school_next_class', 'origin': 'nx1_module', 'until_utc': timestamp(end),
              'scope': 'minutes' if start is not None else 'retained_receipt', 'complete': False}
    if start is None:
        report['requested_receipt'] = receipt
    else:
        report['since_utc'] = timestamp(start)
    probe = ['--lines=1', '--output-fields=_SYSTEMD_UNIT']
    until = '--until=' + boundary(end)
    try:
        # Establish access to this service independently of the device-only message filter.
        if not journal([*probe, until]):
            raise JournalError('journal_missing')
        coverage = start is None or bool(journal([*probe, '--until=' + boundary(start)]))
        selector = ('(?:^| )nx1 tool=school_next_class receipt=' + (receipt or RECEIPT) + ' origin=nx1_module(?: |$)')
        bounds = [until] if start is None else ['--since=' + boundary(start), until]
        rows = journal([*bounds, '--lines=' + str(LIMIT + 1), '--output-fields=MESSAGE',
                        '--case-sensitive=yes', '--grep=' + selector], grep=True)
    except JournalError as exc:
        return dict(report, state=str(exc))
    truncated = len(rows) > LIMIT
    # journalctl -n with --grep may return newest first. Sort independently of delivery order.
    by_receipt = {}
    invalid = False
    for row in rows[:LIMIT]:
        message = row.get('MESSAGE')
        if isinstance(message, str) and not re.search(selector, message):
            continue
        match = AUDIT.fullmatch(message) if isinstance(message, str) else None
        if not match or (receipt and match['receipt'] != receipt):
            invalid = True
            continue
        raw_time = row.get('__REALTIME_TIMESTAMP')
        if not isinstance(raw_time, str) or not re.fullmatch(r'[0-9]{1,17}', raw_time):
            invalid = True
            continue
        us = int(raw_time)
        if us > end or (start is not None and us < start):
            invalid = True
            continue
        outcome = 'received' if match['received'] else 'ok' if match['digest'] else 'error'
        by_receipt.setdefault(match['receipt'], []).append((us, outcome, match['digest'], match['entry'] or 'unreported'))
    records = [pair(key, values) for key, values in sorted(by_receipt.items(), key=lambda item: min(item[1])[0])]
    report['records'] = records
    if truncated:
        return dict(report, state='journal_truncated', event_limit=LIMIT)
    if invalid:
        return dict(report, state='journal_format_invalid')
    if not coverage:
        return dict(report, state='window_coverage_unconfirmed')
    if any(row['state'] not in ('ok', 'error') for row in records):
        return dict(report, state='incomplete_pairs')
    return dict(report, state='matched' if records else 'no_matches', complete=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--minutes', type=int, metavar='1..1440')
    group.add_argument('--receipt', help='exact 32-character lowercase hexadecimal receipt')
    args = parser.parse_args()
    try:
        report = audit(**vars(args))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=True))
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
