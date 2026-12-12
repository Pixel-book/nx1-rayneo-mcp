"""Read the owner's uploaded school timetable from the canonical Workbench calendar."""

from datetime import date, datetime, time as midnight, timedelta, timezone
import re

import gateway
import workbench_bridge as wb


BEIJING = timezone(timedelta(hours=8))
RANGE = re.compile(r'(\d{4}-\d{2}-\d{2})至((?:\d{4}-)?\d{2}-\d{2})文化课')
SOURCE = re.compile(r'^来源[：:]本人上传的[^。；;\r\n]{0,60}文化课课表(?:[。；;\r\n]|$)')
NEXT = '我下节课是什么'
ENABLE = '开启下课提醒'
DISABLE = '关闭下课提醒'
COMMANDS = (NEXT, ENABLE, DISABLE)


def local(ms):
    return datetime.fromtimestamp(ms / 1000, BEIJING)


def start_ms(day):
    return int(datetime.combine(day, midnight.min, BEIJING).timestamp() * 1000)


def read_windows(now_ms):
    day = local(now_ms).date()
    # Adjacent days retain the explicit source range even for an empty or cancelled day.
    events = wb.workbench(wb.MEMORY, {'action':'list_calendar_events',
        'from_ms':start_ms(day - timedelta(days=7)), 'to_ms':start_ms(day + timedelta(days=8))})
    if not isinstance(events, list):
        raise ValueError('school_calendar_incomplete')
    coverage = set()
    windows = []
    seen = set()
    for event in events:
        if (not isinstance(event, dict) or event.get('domain') != 'study' or event.get('enabled') is not True
                or '课表' not in (event.get('category_tags') or [])
                or not SOURCE.match(event.get('description') or '')):
            continue
        days = set()
        for tag in event.get('topic_tags') or []:
            match = RANGE.fullmatch(tag)
            if not match:
                continue
            first, last = match.groups()
            left = date.fromisoformat(first)
            right = date.fromisoformat(last if len(last) == 10 else first[:5] + last)
            if not 0 <= (right - left).days <= 31:
                raise ValueError('school_coverage_invalid')
            days.update(left + timedelta(days=n) for n in range((right - left).days+1))
        if not days:
            continue
        coverage.update(days)
        if event.get('all_day') is not False:
            continue
        ident, title = event.get('id'), event.get('title')
        start, end, rev = (event.get(k) for k in ('occurrence_start_ms','occurrence_end_ms','schedule_revision'))
        if (not isinstance(ident,str) or not ident or not isinstance(title,str) or not 1 <= len(title) <= 100
                or not title.isprintable() or type(start) is not int or type(end) is not int or start >= end
                or type(rev) is not int or rev < 1 or local(start).date() != local(end-1).date()
                or (ident,start) in seen):
            raise ValueError('school_window_invalid')
        seen.add((ident,start))
        if local(start).date() not in days:
            continue
        kind = ('break' if re.search('休息|课间|午休|放假|停课',title) else
                'study' if re.search('自习|自主学习|自修|自由学习',title) else 'lesson')
        location = event.get('location')
        if not isinstance(location,str) or not 1 <= len(location.strip()) <= 60 or not location.isprintable():
            location = None
        windows.append({'id':ident,'title':title,'location':location.strip() if location else None,'kind':kind,'start_ms':start,'end_ms':end,
                        'schedule_revision':rev})
    return coverage, sorted(windows, key=lambda w:(w['start_ms'], w['end_ms'], w['id']))


def public_period(row):
    return {k:row[k] for k in ('title','location','kind','start_ms','end_ms')} if row else None


def day_periods(windows, day):
    periods = [w for w in windows if w['kind'] != 'break' and local(w['start_ms']).date() == day]
    if any(a['end_ms'] > b['start_ms'] for a,b in zip(periods, periods[1:])):
        raise ValueError('school_periods_overlap')
    return periods


def project(now_ms, coverage, windows):
    day = local(now_ms).date()
    result = {'timezone':'Asia/Shanghai', 'now_ms':now_ms, 'date':day.isoformat(),
              'source':'万事屋 v2 · 本人上传的文化课课表', 'coverage':day in coverage,
              'current_period':None, 'next_period':None, 'next_lesson':None}
    later = next((w for w in windows if w['kind'] != 'break' and local(w['start_ms']).date() > day),None)
    if later:
        try:
            later = day_periods(windows, local(later['start_ms']).date())[0]
        except ValueError:
            later = None
    result['next_registered_day_period'] = public_period(later)
    if day not in coverage:
        return dict(result,state='unavailable',reason='date_outside_registered_timetable')
    periods = day_periods(windows, day)
    current = next((w for w in periods if w['start_ms'] <= now_ms < w['end_ms']),None)
    upcoming = [w for w in periods if w['start_ms'] > now_ms]
    result.update(current_period=public_period(current), next_period=public_period(upcoming[0]) if upcoming else None,
                  next_lesson=public_period(next((w for w in upcoming if w['kind']=='lesson'),None)))
    state = 'next_period' if upcoming else ('last_period' if current else 'day_finished' if periods else 'no_registered_classes')
    return dict(result,state=state)


def next_class():
    try:
        plan = wb.workbench(wb.MEMORY, {'action':'get_classroom_plan'})
        if not isinstance(plan,dict) or plan.get('timezone') != 'Asia/Shanghai' or type(plan.get('now_ms')) is not int:
            raise ValueError('school_clock_unavailable')
        # get_classroom_plan also accepts ordinary study-domain appointments. Verify source
        # and coverage before interpreting a window as an actual school period.
        now = plan['now_ms']
        result = project(now, *read_windows(now))
    except (gateway.DeviceError, OSError, ValueError, TypeError, OverflowError):
        result = {'state':'unavailable','reason':'school_timetable_unconfirmed','coverage':None,
                  'timezone':'Asia/Shanghai','current_period':None,'next_period':None,'next_lesson':None}
    result['display_text'] = assistant_answer(result)
    return result


def assistant_answer(info):
    state = info['state']
    if state == 'next_period':
        p = info['next_period']
        reply = f"下节是{p['title']}，{local(p['start_ms']):%H:%M}"
    else:
        if state == 'unavailable' and info.get('reason') != 'date_outside_registered_timetable':
            return '暂时查不到万事屋课表。'
        prefix = {'unavailable': '今天的课表尚未登记', 'no_registered_classes': '今天的课表未登记课程',
                  'last_period': '现在是今天课表的最后一节', 'day_finished': '今天课表中的课程已结束'}[state]
        p = info.get('next_registered_day_period')
        if not p:
            return prefix + '。'
        reply = f"{prefix}。下一次已登记的是{local(p['start_ms']):%m月%d日 %H:%M}的{p['title']}"
    return reply + (f"，{p['location']}" if p.get('location') else '') + '。'


def short_reply(info):
    def label(period, limit):
        place = period.get('location')
        return period['title'][:limit] if not place else f"{period['title'][:7]}·{place[:limit-8]}"
    if info['state'] == 'next_period':
        p = info['next_period']
        return f"下节 {local(p['start_ms']):%m-%d %H:%M} {label(p,16)}"
    if info.get('next_registered_day_period'):
        p = info['next_registered_day_period']
        prefix = '今日缺表' if info['state']=='unavailable' else '今日无后课'
        return f"{prefix}，已排{local(p['start_ms']):%m-%d %H:%M} {label(p,12)}"
    return {'last_period':'当前是课表中的最后一节','day_finished':'今天课表中的课程已结束',
            'no_registered_classes':'课表覆盖今天，未登记课程'}.get(info['state'],'当前没有可核实的课表')


def settings(mode):
    import sqlite3
    from school_bells import settings as bell_settings
    try:
        return bell_settings(mode)
    except (OSError, sqlite3.Error):
        return {'state':'blocked','reason':'school_settings_unavailable','enabled':None}
