"""Wake at a verified classroom boundary. The phone receives only short-lived notices."""

from server_config import DATA_ROOT

from contextlib import closing, contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import select
import sqlite3
import stat
import time

import gateway
import school_schedule as school


GRACE_MS = 90_000
LOG = logging.getLogger('nx1-school-bells')


def path(suffix):
    parent = Path(os.environ.get('NX1_OPERATION_DB',str(DATA_ROOT / 'operations.sqlite'))).parent
    return parent / ('school-bell.' + suffix)


@contextmanager
def database():
    with closing(sqlite3.connect(path('sqlite'), timeout=10)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY, enabled INTEGER, since INTEGER, generation INTEGER, control_ms INTEGER)')
        db.execute('INSERT OR IGNORE INTO config VALUES (1,0,0,0,0)')
        db.execute('CREATE TABLE IF NOT EXISTS health (id INTEGER PRIMARY KEY, state TEXT, checked_ms INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS delivered (event_key TEXT PRIMARY KEY, expires INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, enabled INTEGER)')
        yield db


def wake():
    try:
        fd = os.open(path('fifo'), os.O_WRONLY | os.O_NONBLOCK | getattr(os,'O_NOFOLLOW',0))
    except OSError:
        return
    try:
        if stat.S_ISFIFO(os.fstat(fd).st_mode):
            os.write(fd,b'!')
    except BlockingIOError:
        pass
    finally:
        os.close(fd)


def settings(mode, *, command_id=None, requested_ms=None):
    if mode not in ('status','enable','disable'):
        raise gateway.DeviceError('school_bell_invalid_mode',400)
    with database() as db:
        enabled, since, generation, control = db.execute('SELECT enabled,since,generation,control_ms FROM config WHERE id=1').fetchone()
        if mode != 'status':
            at = requested_ms if requested_ms is not None else max(control+1,time.time_ns() // 1_000_000)
            replay = command_id and db.execute('SELECT 1 FROM commands WHERE id=?',(command_id,)).fetchone()
            if not replay and at > control:
                new = int(mode=='enable')
                if new != enabled:
                    enabled, since, generation = new, at, generation + 1
                    db.execute('DELETE FROM health')
                db.execute('UPDATE config SET enabled=?,since=?,generation=?,control_ms=? WHERE id=1',(enabled,since,generation,at))
            if command_id:
                db.execute('INSERT OR IGNORE INTO commands VALUES (?,?)',(command_id, enabled))
        health = db.execute('SELECT state,checked_ms FROM health WHERE id=1').fetchone()
    if mode != 'status':
        wake()
    return {'enabled':bool(enabled), 'generation':generation, 'since_ms':since or None,
            'state':('disabled' if not enabled else health[0] if health else 'waiting_for_schedule'),
            'last_checked_ms':health[1] if health else None,'timezone':'Asia/Shanghai',
            'delivery_target':'personal_nx1_android', 'glasses_confirmation':'unobserved'}


def record_health(state, now, generation):
    with database() as db:
        if db.execute('SELECT enabled,generation FROM config WHERE id=1').fetchone() == (1,generation):
            db.execute('INSERT OR REPLACE INTO health VALUES (1,?,?)',(state,now))


def event_key(period):
    # Moving one non-recurring event within its day must not ring a second time.
    identity = [period['id'], school.local(period['start_ms']).date().isoformat()]
    return hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()


def post_notice(key, title, expires):
    _, raw = gateway.private_fetch(gateway.RECORDS_PORT, '/v1/school-notice', gateway.RECORDS_KEY,
                                  body={'event_key':key,'title':title,'expires_at_ms':expires},timeout=8)
    receipt = json.loads(raw)
    if not isinstance(receipt,dict) or receipt.get('state') != 'posted_to_android':
        raise gateway.DeviceError('school_android_post_unconfirmed')


def deliver(armed, periods, generation, clock):
    old = armed['period']
    current = next((w for w in periods if w['id']==old['id'] and w['start_ms']==old['start_ms']),None)
    if not current or current['end_ms'] != old['end_ms'] or current['schedule_revision'] != old['schedule_revision']:
        return
    end = current['end_ms']
    next_period = next((w for w in periods if w['start_ms']>=end),None)
    title = (f"下课了，下节 {school.local(next_period['start_ms']):%H:%M} {next_period['title'][:65]}"
             if next_period else '下课了，今天课表中的课程已结束')
    if next_period and next_period.get('location'):
        title = title[:72] + '，地点' + next_period['location'][:24]
    key = event_key(current)
    with database() as db:
        # config writers/other relay processes cannot race this one short, expiring POST.
        enabled, gen = db.execute('SELECT enabled,generation FROM config WHERE id=1').fetchone()
        now = clock()
        if not enabled or gen != generation or not end <= now < end + GRACE_MS:
            return
        if db.execute('SELECT 1 FROM delivered WHERE event_key=?',(key,)).fetchone():
            return
        post_notice(key,title,end+GRACE_MS)
        db.execute('INSERT INTO delivered VALUES (?,?)',(key,end+GRACE_MS))


def step(armed, clock=lambda: time.time_ns() // 1_000_000):
    config = settings('status')
    if not config['enabled']:
        return None, None
    now, gen = clock(), config['generation']
    if armed and (armed['generation'] != gen or now >= armed['period']['end_ms'] + GRACE_MS):
        armed = None
    try:
        coverage, windows = school.read_windows(now)
        now = clock()
        day = school.local(now).date()
        if day not in coverage:
            record_health('date_outside_registered_timetable',now,gen)
            return None, 1800
        periods = school.day_periods(windows, day)
        if armed and now >= armed['period']['end_ms']:
            deliver(armed, periods, gen, clock)
        # Only occurrences seen before their end can be armed. Restarts/enables never catch up.
        upcoming = next((w for w in periods if w['end_ms'] > now),None)
        if upcoming is None:
            record_health('no_upcoming_boundary',now,gen)
            return None, 1800
        record_health('waiting_for_boundary',now,gen)
        return {'period':upcoming,'generation':gen}, max(.05,min(300,(upcoming['end_ms']-now)/1000))
    except (gateway.DeviceError, OSError, ValueError, TypeError, OverflowError) as exc:
        # No private schedule text in logs. Keep a due occurrence retryable only within its short TTL.
        LOG.warning('school timetable or immediate delivery unavailable (%s)',type(exc).__name__)
        record_health('blocked',clock(),gen)
        if armed:
            until = (armed['period']['end_ms'] - clock())/1000
            if 0 < until < 120:
                return armed, until
            if -GRACE_MS/1000 < until <= 0:
                return armed, max(.05,min(5,until+GRACE_MS/1000))
        return armed, 120


def run():
    fifo = path('fifo')
    try:
        os.mkfifo(fifo,0o600)
    except FileExistsError:
        pass
    fd = os.open(fifo,os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise OSError('school_bell_wake_not_fifo')
        armed = None
        while True:
            try:
                armed, seconds = step(armed)
            except (OSError, sqlite3.Error):
                LOG.warning('school bell local state unavailable')
                armed, seconds = None, 60
            ready, _, _ = select.select([fd], [], [], None if seconds is None else max(.05, seconds))
            if ready:
                os.read(fd,4096)
    finally:
        os.close(fd)
