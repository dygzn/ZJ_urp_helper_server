"""登录页公开汇总，不返回账号、设备或注册明细。"""
from datetime import datetime
from functools import lru_cache
import logging
import time
from threading import Lock

from database import get_db
from services.activity_service import BEIJING_TIME, get_today_activity
from services.binding_archive_service import historical_users
from services.member_service import beijing_datetime
from services.weekly_activity import weekly_activity


_lock = Lock()


@lru_cache(maxsize=1)
def _summary(today, minute):
    result = {}
    try:
        with get_db() as conn:
            users = historical_users(conn)
        result['total_users'] = sum(bool(row['username']) for row in users)
        dates = (beijing_datetime(row['first_bind_time']) for row in users if row['username'])
        first = min((dt.date() for dt in dates if dt and dt.date() <= today), default=None)
        if first:
            result['running_days'] = (today - first).days + 1
    except Exception:
        logging.getLogger(__name__).exception('登录页历史用户统计不可用')
    try:
        activity = weekly_activity.snapshot(today.toordinal())
        if activity['active_days'] > 1:
            result.update(activity)
    except Exception:
        logging.getLogger(__name__).exception('登录页活跃统计不可用')
    return result


def site_stats():
    with _lock:
        result = _summary(datetime.now(BEIJING_TIME).date(), int(time.monotonic() // 60)).copy()
    # 首日或多日统计不可用时，直接读取后台今日总人数，不缓存或公开来源明细。
    if 'active_days' not in result:
        try:
            result.update(active_days=1, active_users=get_today_activity()['active_users'])
        except OSError:
            logging.getLogger(__name__).warning('今日活跃统计暂不可用')
    return result
