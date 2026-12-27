"""汇总持久化的原始课表和考试占用，不读取个人编辑或临时会话。"""

import logging
import os
import re
import threading
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from constants import DATA_DIR
from services.config_service import get_config, load_json_file, save_json_file
from services.personal_schedule_service import CHINA, schedule_semester_key
from services.urp_service import get_schedule_period_times

_ROOT = Path('user_data')
_CACHE = Path(DATA_DIR) / 'classrooms.json'
_index_lock = threading.Lock()
_cached_index = None
_prebuild_lock = threading.Lock()
_prebuild_pid = None
_NON_CLASSROOM = re.compile(r'待定|未定|线上|在线|网课|网络|虚拟|校外|操场|体育场|体育馆|球场|游泳池|田径场|国交楼|国际交流楼')
_EXAM_TIME = re.compile(r'(?<!\d)([01]?\d|2[0-3]):([0-5]\d)\s*[-–—~至]\s*([01]?\d|2[0-3]):([0-5]\d)(?!\d)')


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


@lru_cache(maxsize=128)
def teaching_block(label):
    # 避免将实验楼 A 等名称误归到教 A。
    match = re.fullmatch(r'(?:仙林(?:校区)?)?(?:教学楼|教学|教)?[-(]?([ABC])\)?(?:教学楼|楼|栋|座)?', label)
    return match[1] if match else ''


@lru_cache(maxsize=4096)
def room_identity(parts):
    """同一校园内，教 A 的 A-201 与教学楼 A 的 201 使用同一个占用键。"""
    campus, building, number = parts
    block = teaching_block(building)
    if block:
        number = re.sub(rf'^(?:(?:教)?{block})?-?(?=[0-9])', '', number)
    return campus, block or building, number


def _raw_calendar(path, reset_ns):
    # 直接读取持久目录，避免 user_data_file 被当前请求的临时会话重定向。
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_mtime_ns < reset_ns:
            return None
    except FileNotFoundError:
        return None
    return load_json_file(path)


def _raw_calendars(reset_ns):
    if not _ROOT.exists():
        return
    for folder in _ROOT.iterdir():
        if folder.name.startswith('.') or folder.is_symlink() or not folder.is_dir():
            continue
        yield (folder.name, _raw_calendar(folder / 'schedule.json', reset_ns),
               _raw_calendar(folder / 'exams.json', reset_ns))


def exam_slots(data, *, strict=False):
    """兼容按周存储的教务原始记录与扁平列表。缺少地点的考试仍影响个人日程。"""
    groups = data.items() if isinstance(data, dict) else [(None, data)]
    for group, records in groups:
        if not isinstance(records, list):
            continue
        for exam in records:
            if not isinstance(exam, dict):
                continue
            week = str(exam.get('考试周次') or exam.get('week') or group).strip()
            day = str(exam.get('考试星期') or exam.get('day')).strip()
            time = unicodedata.normalize('NFKC', str(exam.get('考试时间') or exam.get('time')))
            if strict and group is not None and week.lstrip('0') != str(group).strip().lstrip('0'):
                continue
            match = _EXAM_TIME.fullmatch(time.strip()) if strict else _EXAM_TIME.search(time)
            if (not match or not re.fullmatch(r'0?[1-9]|1[0-9]|2[0-5]', week)
                    or not re.fullmatch(r'0?[1-7]', day)):
                continue
            h1, m1, h2, m2 = map(int, match.groups())
            if (h1, m1) >= (h2, m2):
                continue
            room = room_parts({'校区': exam.get('校区', exam.get('campus', '')),
                               '教学楼': exam.get('教学楼', exam.get('building', '')),
                               '教室': exam.get('教室', exam.get('room', ''))})
            yield int(week), int(day), h1 * 60 + m1, h2 * 60 + m2, room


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
    exams = {}
    weeks = set()
    clocks = []
    aliases = {}
    for username, schedule, records in _raw_calendars(int(config.get('semester_cache_reset_at_ns') or 0)):
        for week, day, begin, stop, parts in exam_slots(records):
            if not parts:
                continue
            identity = room_identity(parts)
            aliases.setdefault(identity, parts)
            exams.setdefault(identity, {}).setdefault(f'{week}-{day}', set()).add((begin, stop))
        if not isinstance(schedule, dict):
            continue
        periods = period_minutes(username)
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
                identity = room_identity(parts)
                if identity not in occupancy:
                    aliases[identity] = parts
                weeks.add(int(week))
                key = f'{week}-{day}'
                days = occupancy.setdefault(identity, {})
                mask = ((1 << (end - start + 1)) - 1) << (offset + start - 1)
                days[key] = days.get(key, 0) | mask
    # 优先使用课表房号，考试独有的教室只用于显示占用。
    names = {key: ' '.join(filter(None, parts)) for key, parts in aliases.items()}
    return {'available_weeks': sorted(weeks),
            'occupancy': dict(sorted((names[k], days) for k, days in occupancy.items())),
            'exams': {names[k]: {day: sorted(spans) for day, spans in days.items()} for k, days in exams.items()},
            'clocks': clocks, 'locations': dict(sorted((names[k], parts) for k, parts in aliases.items()))}


def _prepare_index(snapshot):
    """公共索引和校区覆盖信息一起发布，旧请求可以继续只读使用上一版。"""
    locations = {name: tuple(parts) for name, parts in snapshot['locations'].items()}
    coverage = defaultdict(set)
    buildings = defaultdict(set)
    for name, (campus, building, _) in locations.items():
        if building:
            buildings[campus].add(building)
        days = snapshot['occupancy'].get(name, {})
        coverage[campus].update(int(slot.split('-')[0]) for slot in days)
    return MappingProxyType({
        'key': tuple(snapshot['key']),
        'updated_at': snapshot['updated_at'],
        'retry_at': snapshot.get('retry_at', 0),
        'available_weeks': tuple(snapshot['available_weeks']),
        'clocks': tuple(tuple(map(tuple, periods)) for periods in snapshot['clocks']),
        'occupancy': MappingProxyType({
            name: MappingProxyType(days) for name, days in snapshot['occupancy'].items()
        }),
        'exams': MappingProxyType({
            name: MappingProxyType({day: tuple(map(tuple, spans)) for day, spans in days.items()})
            for name, days in snapshot['exams'].items()
        }),
        'locations': MappingProxyType(locations),
        'coverage': MappingProxyType({campus: frozenset(weeks) for campus, weeks in coverage.items()}),
        'campuses': tuple(sorted(campus for campus in coverage if campus)),
        'buildings': MappingProxyType({campus: tuple(sorted(names)) for campus, names in buildings.items()}),
    })


def _cache_stamp():
    try:
        stat = _CACHE.stat()
    except FileNotFoundError:
        return None
    return (_CACHE, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _fresh(snapshot, key, now):
    # 学期刚切换时，首份课表可能还没落盘。
    return snapshot['key'] == key and (bool(snapshot['occupancy']) or snapshot['retry_at'] > now.timestamp())


def _read_index(stamp, key, now):
    raw = load_json_file(_CACHE) if stamp is not None else None
    if isinstance(raw, dict) and raw.get('key') == list(key):
        try:
            snapshot = _prepare_index(raw)
            if _fresh(snapshot, key, now):
                return snapshot
        except (KeyError, TypeError, ValueError, AttributeError):
            # 文件损坏或缺少字段，重新读取原始课表。
            pass
    return None


def _index(config, now):
    # 北京时间凌晨四点换日；跨学期立即失效。每个进程只持有当前文件的一版。
    global _cached_index
    key = (5, schedule_semester_key(config), (now - timedelta(hours=4)).date().isoformat())
    with _index_lock:
        # 读前取版本，避免将旧内容标记为新文件。有效文件可直接读取，无需写权限。
        stamp = _cache_stamp()
        if _cached_index is not None and stamp == _cached_index[0]:
            snapshot = _cached_index[1]
            if _fresh(snapshot, key, now):
                return snapshot
        else:
            snapshot = _read_index(stamp, key, now)
            if snapshot is not None:
                _cached_index = stamp, snapshot
                return snapshot
        _cached_index = None
        stamp, snapshot = _load_or_build(config, key, now, stamp)
        if stamp is not None:
            _cached_index = stamp, snapshot
        return snapshot


def _load_or_build(config, key, now, previous_stamp):
    _CACHE.parent.mkdir(parents=True, exist_ok=True)
    with _CACHE.with_suffix('.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        # 持锁后重新检查其他进程的发布。
        stamp = _cache_stamp()
        if stamp != previous_stamp:
            snapshot = _read_index(stamp, key, now)
            if snapshot is not None:
                return stamp, snapshot
        snapshot = _build_index(config)
        snapshot.update(key=key, updated_at=now.strftime('%Y-%m-%d %H:%M:%S'))
        if not snapshot['occupancy']:
            snapshot['retry_at'] = now.timestamp() + 300
        prepared = _prepare_index(snapshot)
        save_json_file(_CACHE, snapshot)
        return _cache_stamp(), prepared


def _prebuild_loop():
    while True:
        now = datetime.now(CHINA)
        target = now.replace(hour=4, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        time.sleep((target - now).total_seconds())
        try:
            # 从未使用过空教室或自习的部署无需定时遍历用户目录。
            if _CACHE.is_file():
                _index(get_config(fresh=True), datetime.now(CHINA))
        except Exception as exc:
            # 文件异常可能包含账号目录，只记录异常类型。
            logging.warning('空教室索引预构建失败（%s），查询时将重试', type(exc).__name__)


def start_classroom_prebuild():
    """主服务进程启动一次；只在北京时间 04:00 主动刷新，查询仍可同步重建。"""
    global _prebuild_pid
    with _prebuild_lock:
        pid = os.getpid()
        if _prebuild_pid == pid:
            return
        try:
            threading.Thread(target=_prebuild_loop, name='classroom-prebuild', daemon=True).start()
        except RuntimeError:
            logging.exception('空教室索引预构建线程启动失败，查询时将重试')
        else:
            _prebuild_pid = pid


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
            # 兼容旧版按节号查询，任一已收录作息与考试重叠都视为占用。
            for a, b in snapshot['exams'].get(name, {}).get(f'{week}-{day}', ()):
                for periods in snapshot['clocks']:
                    for i, (begin, stop) in enumerate(periods):
                        if a < stop and begin < b:
                            mask |= 1 << i
            if not mask & requested:
                occupied = [i + 1 for i in range(10) if mask & (1 << i)]
                rooms.append({'name': name, 'occupied': occupied})
    return {'rooms': rooms, 'total': len(occupancy), 'updated_at': snapshot['updated_at'],
            'available_weeks': list(snapshot['available_weeks'])}
