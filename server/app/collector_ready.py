"""Read-only systemd preflight for repeated collections while phone forwards are down."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

WAIT = 75
FULL_RETRY_MS = 30 * 60_000
OFFLINE = 'device_offline_or_timeout'
SOURCES = {
    'captions': ('NX1_CLASS_CAPTURE_ROOT', 'captures', 'captures.sqlite3'),
    'diagnostics': ('NX1_DIAGNOSTIC_ROOT', 'diagnostics', 'collector.sqlite3'),
    'lifelog': ('NX1_LIFELOG_JOURNAL_ROOT', 'lifelog', 'lifelog.sqlite3'),
}


def offline_attempt(job, data_root):
    """Return the time of a persisted failure, never a hypothesis about missing records."""
    setting, folder, name = SOURCES[job]
    path = Path(os.environ.get(setting, data_root / folder)) / name
    if not path.is_file() or path.resolve() != path:
        return None
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
        db.execute('BEGIN')
        if job == 'captions':
            row = db.execute("""SELECT next_check_ms FROM preserved_sync WHERE id=1
                AND last_error='caption_preserved_source_unavailable'
                AND identity_blocked=0 AND lease_token IS NULL""").fetchone()
            # PreservedCaptureSync reserves a minute at the start of each attempt.
            return row[0] - 60_000 if row else None
        if not db.execute('SELECT 1 FROM lease WHERE id=1 AND token IS NULL').fetchone():
            return None
        if job == 'diagnostics':
            state = {k: json.loads(v) for k, v in db.execute("""SELECT key,value FROM state
                WHERE key IN ('last_error','last_attempt_at_ms','outage','enabled','last_prune_error')""")}
            outage = state.get('outage')
            if (state.get('enabled', True) is True and not state.get('last_prune_error')
                    and state.get('last_error') == OFFLINE and isinstance(outage, dict)
                    and outage.get('code') == OFFLINE and outage.get('incident_id')
                    and outage.get('occurrences', 0) >= 1 and not outage.get('recovery_at')):
                return state.get('last_attempt_at_ms')
        else:
            meta = {k: json.loads(v) for k, v in db.execute("""SELECT key,value FROM meta
                WHERE key IN ('last_error','last_attempt_at_ms','identity_blocked')""")}
            if (not meta.get('identity_blocked') and meta.get('last_error') == {'code': OFFLINE, 'status': 503}
                    and db.execute("SELECT 1 FROM gaps WHERE end_ms IS NULL AND reason='device_offline' LIMIT 1").fetchone()):
                return meta.get('last_attempt_at_ms')
    return None


def main(job, data_root):
    try:
        at = offline_attempt(job, data_root)
        if type(at) is not int or not 0 <= time.time_ns() // 1_000_000 - at < FULL_RETRY_MS:
            return 0
        from gateway import ARC_PORT, RECORDS_PORT, _wake_tunnel
        if not (0 < ARC_PORT <= 65535 and 0 < RECORDS_PORT <= 65535):
            return 0
        # Inspect only the two configured local listeners. No device RPC or connection.
        result = subprocess.run(['ss', '-Hltn', f'( sport = :{ARC_PORT} or sport = :{RECORDS_PORT} )'],
                                capture_output=True, timeout=1.5)
        if result.returncode or result.stdout or result.stderr:
            return 0
        _wake_tunnel()
        print(json.dumps({'state': 'waiting_for_device', 'collector': job, 'synced': False,
                          'retryable': True, 'last_attempt_at_ms': at}))
        return WAIT
    except Exception:
        # Unavailable tools, old schemas or unreadable metadata must run the real job.
        return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1], Path(sys.argv[2])) if len(sys.argv) == 3 else 0)
