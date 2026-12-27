"""按本地教务原始课表推算教室空闲情况，不读取个人编辑或临时会话。"""

import os
import re
import unicodedata
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from constants import DATA_DIR
from services.config_service import load_json_file, save_json_file
from services.personal_schedule_service import CHINA, schedule_semester_key
from services.urp_service import get_schedule_period_times

_ROOT = Path('user_data')
_CACHE = Path(DATA_DIR) / 'classrooms.json'
_NON_CLASSROOM = re.compile(r'待定|未定|线上|在线|网课|网络|虚拟|校外|操场|体育场|体育馆|球场|游泳池|田径场')


def room_parts(course):
    fields = (course.get('校区', ''), course.get('教学楼', ''), course.get('教室', ''))
    if not all(isinstance(value, (str, int)) for value in fields):
        return None
    return _normalize_room(*fields)


@lru_cache(maxsize=4096)
def _normalize_room(campus, building, room):
    parts = []
    for value in (campus, building, room):
        part = ''.join(unicodedata.normalize('NFKC', str(value)).split()).upper()
        if len(part) > 60 or _NON_CLASSROOM.search(part):
            return None
        parts.append(part)
    # “位置”可能仅含校区和楼名，缺少明确房号时不推断。
    if not re.search('[0-9]', parts[-1]):
        return None
    return tuple(parts)


def _raw_schedules(reset_ns):
    if not _ROOT.exists():
        return
    for folder in _ROOT.iterdir():
        if folder.name.startswith('.') or folder.is_symlink() or not folder.is_dir():
            continue
        # 直接读取持久目录，避免 user_data_file 被当前请求的临时会话重定向。
        path = folder / 'schedule.json'
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime_ns < reset_ns:
                continue
        except FileNotFoundError:
            continue
        schedule = load_json_file(path)
        if isinstance(schedule, dict):
            yield schedule, period_minutes(folder.name)


def period_minutes(username):
    times = get_schedule_period_times(username)
    return tuple((h1 * 60 + m1, h2 * 60 + m2) for (h1, m1), (h2, m2) in times.values())


def course_slot(course):
    if not isinstance(course, dict):
        return None
    try:
        day, start = int(course['星期']), int(course['节次'])
        length = int(course.get('节数') or 1)
    except (ValueError, TypeError, KeyError, OverflowError):
        return None
    if 1 <= day <= 7 and 1 <= start <= 10 and length > 0:
        return day, start, min(start + length - 1, 10)
    return None


def _build_index(config):
    occupancy = {}
    weeks = set()
    clocks = []
    locations = {}
    for schedule, periods in _raw_schedules(int(config.get('semester_cache_reset_at_ns') or 0)):
        if periods not in clocks:
            clocks.append(periods)
        # 每套作息占 10 位，只保留钟点和教室，不保存提供者信息。
        offset = clocks.index(periods) * 10
        for week, courses in schedule.items():
            if not re.fullmatch(r'[1-9]|1[0-9]|2[0-5]', week) or not isinstance(courses, list):
                continue
            for course in courses:
                slot = course_slot(course)
                if not slot:
                    continue
                parts = room_parts(course)
                if not parts:
                    continue
                day, start, end = slot
                name = ' '.join(filter(None, parts))
                locations[name] = parts
                weeks.add(int(week))
                key = f'{week}-{day}'
                days = occupancy.setdefault(name, {})
                mask = ((1 << (end - start + 1)) - 1) << (offset + start - 1)
                days[key] = days.get(key, 0) | mask
    return {'available_weeks': sorted(weeks), 'occupancy': dict(sorted(occupancy.items())),
            'clocks': clocks, 'locations': locations}


def _index(config, now):
    # 北京时间凌晨四点换日；跨学期立即失效。
    key = [3, schedule_semester_key(config), (now - timedelta(hours=4)).date().isoformat()]

    def fresh(snapshot):
        if not isinstance(snapshot, dict) or snapshot.get('key') != key:
            return False
        # 学期刚切换时，首份课表可能还没落盘。
        return bool(snapshot.get('occupancy')) or snapshot.get('retry_at', 0) > now.timestamp()

    snapshot = load_json_file(_CACHE)
    if fresh(snapshot):
        return snapshot

    _CACHE.parent.mkdir(parents=True, exist_ok=True)
    with _CACHE.with_suffix('.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        # 其他 worker 可能已经在等待期间完成了汇总。
        snapshot = load_json_file(_CACHE)
        if fresh(snapshot):
            return snapshot
        snapshot = _build_index(config)
        snapshot.update(key=key, updated_at=now.strftime('%Y-%m-%d %H:%M:%S'))
        if not snapshot['occupancy']:
            snapshot['retry_at'] = now.timestamp() + 300
        save_json_file(_CACHE, snapshot)
        return snapshot


def query_classrooms(config, week, day, start, end):
    if not (1 <= week <= 25 and 1 <= day <= 7 and 1 <= start <= end <= 10):
        raise ValueError('周次、星期或节次超出范围')
    snapshot = _index(config, datetime.now(CHINA))
    occupancy = snapshot['occupancy']
    rooms = []
    if week in snapshot['available_weeks']:
        requested = ((1 << (end - start + 1)) - 1) << (start - 1)
        for name, days in occupancy.items():
            packed = days.get(f'{week}-{day}', 0)
            mask = 0
            while packed > 0:
                mask |= packed & 1023
                packed >>= 10
            if not mask & requested:
                occupied = [i + 1 for i in range(10) if mask & (1 << i)]
                rooms.append({'name': name, 'occupied': occupied})
    return {'rooms': rooms, 'total': len(occupancy), 'updated_at': snapshot['updated_at'],
            'available_weeks': snapshot['available_weeks']}
