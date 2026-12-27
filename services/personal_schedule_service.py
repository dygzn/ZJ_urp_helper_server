"""按原始教务课表生成课程标识和时间；个人课程表仅保留旧数据迁移与过期会话清理。"""
import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from database import get_db
from services.temporary_session_service import current_temporary_session

try:
    CHINA = ZoneInfo('Asia/Shanghai')
except ZoneInfoNotFoundError:
    # Windows 未安装 IANA 时区库时也能使用当前中国标准时间，不新增依赖。
    CHINA = timezone(timedelta(hours=8), 'Asia/Shanghai')


def create_personal_tables(conn, db_type):
    text = 'LONGTEXT' if db_type == 'mysql' else 'TEXT'
    suffix = ' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4' if db_type == 'mysql' else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS personal_schedule_state (
        owner_key VARCHAR(160) NOT NULL, semester_key VARCHAR(64) NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (owner_key, semester_key)
    ){suffix}''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS personal_schedule_items (
        id VARCHAR(160) NOT NULL, owner_key VARCHAR(160) NOT NULL,
        semester_key VARCHAR(64) NOT NULL, kind VARCHAR(16) NOT NULL,
        source_id VARCHAR(160), series_id VARCHAR(160) NOT NULL, original_week INTEGER NOT NULL,
        event_json {text} NOT NULL, version INTEGER NOT NULL, updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (owner_key, semester_key, id)
    ){suffix}''')
    undo_index = ', INDEX idx_personal_schedule_undo_expiry (expires_at)' if db_type == 'mysql' else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS personal_schedule_undo (
        token VARCHAR(32) NOT NULL PRIMARY KEY, owner_key VARCHAR(160) NOT NULL,
        semester_key VARCHAR(64) NOT NULL, revision INTEGER NOT NULL,
        expires_at DOUBLE NOT NULL, changes_json {text} NOT NULL{undo_index}
    ){suffix}''')
    if db_type != 'mysql':
        conn.execute('CREATE INDEX IF NOT EXISTS idx_personal_schedule_undo_expiry ON personal_schedule_undo (expires_at)')


def schedule_semester_key(config):
    return hashlib.sha256(json.dumps([config.get('semester_start'), config.get('semester_cache_reset_at_ns')],
        ensure_ascii=False).encode()).hexdigest()


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:32]


def parse_time(value):
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CHINA)
        return dt.astimezone(CHINA).replace(second=0, microsecond=0)
    except (ValueError, TypeError):
        raise ValueError('无效的课程时间')


def identify_schedule(schedule, semester_start, period_times):
    try:
        start = datetime.strptime(semester_start, '%Y-%m-%d').replace(tzinfo=CHINA)
    except (ValueError, TypeError):
        return copy.deepcopy(schedule or {})
    if start.weekday() != 0:
        return copy.deepcopy(schedule or {})

    result = {}
    for week_key, courses in (schedule or {}).items():
        try:
            week = int(week_key)
        except (TypeError, ValueError):
            continue
        if not 1 <= week <= 25 or not isinstance(courses, list):
            continue
        seen = {}
        result[str(week)] = []
        for raw in courses:
            if not isinstance(raw, dict):
                continue
            item = copy.deepcopy(raw)
            result[str(week)].append(item)
            try:
                day, section, duration = int(raw['星期']), int(raw['节次']), max(1, int(raw.get('节数', 1)))
            except (ValueError, TypeError, KeyError):
                continue
            if not 1 <= day <= 7 or section not in period_times:
                continue
            end_period = min(section + duration - 1, max(period_times))
            series = 'urp:' + _hash([raw.get('课程号'), raw.get('课程名'), raw.get('教师'), day, section, duration])
            index = seen.get(series, 0)
            seen[series] = index + 1
            date = start + timedelta(days=(week - 1) * 7 + day - 1)
            begin = date.replace(hour=period_times[section][0][0], minute=period_times[section][0][1])
            end = date.replace(hour=period_times[end_period][1][0], minute=period_times[end_period][1][1])
            item.update(
                event_id=f'{series}:{week}:{index}', series_id=series, source='urp',
                start_at=begin.isoformat(timespec='seconds'), end_at=end.isoformat(timespec='seconds'),
                time_mode='period',
            )
            item.update({'星期': day, '节次': section, '节数': end_period - section + 1})
    return result


def _missing_table(exc):
    return ('no such table' in str(exc).lower() or (getattr(exc, 'args', [None])[0] == 1146))


def clear_temporary_personal_schedule(session_ids):
    if not session_ids: return
    try:
        with get_db() as conn:
            for session_id in session_ids:
                for table in ('personal_schedule_items', 'personal_schedule_state', 'personal_schedule_undo'):
                    conn.execute(f'DELETE FROM {table} WHERE owner_key=?', ('session:'+session_id,))
    except Exception as exc:
        if not _missing_table(exc): raise


def decode_school_schedule(content):
    value = json.loads(content.decode('utf-8'))
    return value if isinstance(value, dict) else {}


def _prepare_school_schedule(content, semester_start, periods):
    raw = decode_school_schedule(content)
    return any(raw.values()), identify_schedule(raw, semester_start, dict(periods))


_cached_school_schedule = lru_cache(maxsize=32)(_prepare_school_schedule)


def school_schedule(username, content, config, period_times):
    """按文件、学期和作息缓存只读结果，临时会话不保留课表副本。"""
    semester_start = config.get('semester_start')
    cacheable = (not current_temporary_session(username) and len(content) <= 256 * 1024
                 and isinstance(semester_start, (str, type(None))))
    prepare = _cached_school_schedule if cacheable else _prepare_school_schedule
    return prepare(content, semester_start, tuple(period_times.items()))
