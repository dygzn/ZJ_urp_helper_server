"""按教务账号和开学日期保存自习时段，可选保留用户确认的教室。"""

import json
from contextlib import ExitStack
from datetime import datetime

from database import get_db


class PlanConflict(RuntimeError):
    """客户端仍基于旧学期或旧版本编辑计划。"""


def _identity(username, config):
    if not isinstance(username, str) or not username or len(username) > 64 or username != username.strip():
        raise ValueError('教务账号无效，请重新登录。')
    try:
        start = datetime.strptime(str(config.get('semester_start', '')).strip(), '%Y-%m-%d').date()
        if start.weekday() != 0:
            raise ValueError
    except ValueError:
        raise ValueError('学期开始日期未配置或无效，请联系管理员。') from None
    return username, start.isoformat()


def _location(value):
    if not isinstance(value, str) or len(value) > 60 or not value.isprintable():
        raise ValueError('请选择有效的校区和教学楼。')
    return value.strip()


def validate_slots(slots, limit=128):
    if not isinstance(slots, list) or len(slots) > limit:
        raise ValueError(f'每周最多保存 {limit} 个自习时段。')
    checked = []
    for item in slots:
        if not isinstance(item, dict):
            raise ValueError('自习时段格式错误。')
        day, start, end = item.get('day'), item.get('start'), item.get('end')
        if type(day) is not int or not 1 <= day <= 7:
            raise ValueError('请选择有效的星期。')
        if type(start) is not int or type(end) is not int or not 360 <= start < end <= 1380:
            raise ValueError('请选择 06:00 至 23:00 之间的时间，结束时间须晚于开始时间。')
        slot = dict(day=day, start=start, end=end, campus=_location(item.get('campus', '')),
                    building=_location(item.get('building', '')))
        if 'room' in item:
            room = item['room']
            if not isinstance(room, str) or not room.strip() or len(room) > 182 or not room.isprintable():
                raise ValueError('请选择有效教室。')
            slot['room'] = room.strip()
        checked.append(slot)
    checked.sort(key=lambda s: (s['day'], s['start']))
    for previous, current in zip(checked, checked[1:]):
        if previous['day'] == current['day'] and previous['end'] > current['start']:
            raise ValueError('同一天的自习时段不能重叠。')
    return checked


def remaining_slots(previous, selected):
    """按分钟扣除本次操作的范围，保留其他时段及原先指定的教室。"""
    remaining = previous
    for cut in selected:
        parts = []
        for slot in remaining:
            if slot['day'] != cut['day'] or slot['end'] <= cut['start'] or slot['start'] >= cut['end']:
                parts.append(slot)
                continue
            if slot['start'] < cut['start']:
                parts.append(dict(slot, end=cut['start']))
            if cut['end'] < slot['end']:
                parts.append(dict(slot, start=cut['end']))
        remaining = parts
    return remaining


def merge_legacy_week(previous, visible, kept):
    """旧页面只发送剩余列表，不能把其他时段被临时遮挡的分钟一并删除。"""
    removed = [slot for slot in visible if slot not in kept]
    inserted = [slot for slot in kept if slot not in visible]
    for old in removed:
        # 读取后考试可能撤销。一次改动涉及多段，且其中一段仅剩同地点的
        # 局部片段时，无法区分旧空档和用户主动缩短，要求重新核对。
        fragments = [
            item for item in inserted
            if old['day'] == item['day'] and old['start'] <= item['start'] and item['end'] <= old['end']
            and all(old.get(field) == item.get(field) for field in ('campus', 'building', 'room'))
        ]
        if len(fragments) > 1 or (fragments and len(removed) > 1):
            raise PlanConflict('自习时段需要重新核对，请刷新页面后再保存。')
    if previous == visible:
        return kept
    return validate_slots(remaining_slots(previous, removed + inserted) + inserted)


def change_study_session(previous, change, *, multiple=False):
    """从原计划一次扣除所有明确选中的区间，再校验最终替代时段。"""
    key = 'targets' if multiple else 'target'
    if not isinstance(change, dict) or set(change) != {key, 'replacements'}:
        raise ValueError('请指定要调整或取消的自习。')
    targets = validate_slots(change[key] if multiple else [change[key]])
    if not targets:
        raise ValueError('请指定要调整或取消的自习。')
    days = {slot['day'] for slot in targets}
    replacements = validate_slots(change['replacements'])
    if any(slot['day'] not in days for slot in replacements):
        raise ValueError('只能调整当天的自习。')

    # 同一个原时段可能因新排课分成多个空档，不能删除其余部分或丢失指定教室。
    for target in targets:
        day, start, end = target['day'], target['start'], target['end']
        if not any(s['day'] == day and s['start'] <= start and end <= s['end'] for s in previous):
            raise PlanConflict('这次自习已变更，请刷新日程表后再试。')
    retained = remaining_slots(previous, targets)
    if any(new['day'] == old['day'] and new['start'] < old['end'] and old['start'] < new['end']
           for new in replacements for old in retained):
        raise PlanConflict('调整后的时段与已保存的自习重叠，请刷新日程表后再试。')
    return retained, replacements


def read_plan(username, config):
    key = _identity(username, config)
    with get_db(config) as conn:
        row = conn.execute('''SELECT revision, slots_json FROM study_plans
                              WHERE username=? AND semester_start=?''', key).fetchone()
    if row is None:
        return dict(first=key[1], revision=0, slots=[])
    data = json.loads(row['slots_json'])
    if isinstance(data, list):  # 旧版以每周重复的数组保存
        return dict(first=key[1], revision=row['revision'], slots=data)
    weeks = {}
    for week, items in data['weeks'].items():
        weeks[week] = []
        for day, start, end, loc in items:
            place = data['places'][loc]
            slot = dict(day=day, start=start, end=end, campus=place[0], building=place[1])
            if len(place) > 2:
                slot['room'] = place[2]
            weeks[week].append(slot)
    return dict(first=key[1], revision=row['revision'], slots=data['slots'], weeks=weeks)


def _serialize(slots, weeks):
    if not weeks:
        return json.dumps(slots, ensure_ascii=False, separators=(',', ':'))
    # 同一地点每学期只记一次，按周保存空列表也代表已确认的选择。
    places, packed = {}, {}
    for week, items in weeks.items():
        packed[week] = []
        for s in items:
            place = (s['campus'], s['building'])
            if 'room' in s:
                place += (s['room'],)
            packed[week].append([s['day'], s['start'], s['end'], places.setdefault(place, len(places))])
    encoded = json.dumps(dict(slots=slots, weeks=packed, places=list(places)),
                         ensure_ascii=False, separators=(',', ':'))
    if len(encoded.encode('utf-8')) > 65535:
        raise ValueError('本学期自习计划过长，请减少零散时段。')
    return encoded


def save_plan(username, config, first, revision, slots, *, week=None, verified_exams=None, verified_courses=None):
    key = _identity(username, config)
    if first != key[1]:
        raise PlanConflict('学期已切换，请刷新计划后再试。')
    if type(revision) is not int or not 0 <= revision < 2**53 - 1:
        raise ValueError('自习计划版本无效，请刷新后再试。')
    checked = validate_slots(slots, limit=21 if week is None else 128)
    weeks, recurring = {}, checked
    if revision:
        existing = read_plan(username, config)
        if existing['revision'] != revision:
            raise PlanConflict('自习计划已在其他页面或设备更新，请刷新后再试。')
        weeks = existing.get('weeks', {})
        if week is not None:
            recurring = existing['slots']
    elif week is not None:
        recurring = []
    if week is not None:
        if type(week) is not int or not 1 <= week <= 25:
            raise ValueError('请选择有效教学周。')
        weeks[str(week)] = checked
    encoded = _serialize(recurring, weeks)
    # 首次创建依赖唯一键，后续写入只接受调用者刚读到的版本。
    # 清空时保留空列表和递增版本，防止旧设备用初始版本恢复已删除的计划。
    with ExitStack() as commit_guard, get_db(config) as conn:
        if revision == 0:
            result = conn.execute('''INSERT OR IGNORE INTO study_plans
                (username, semester_start, revision, slots_json) VALUES (?, ?, 1, ?)''', (*key, encoded))
        else:
            result = conn.execute('''UPDATE study_plans SET revision=revision+1, slots_json=?
                WHERE username=? AND semester_start=? AND revision=?''', (encoded, *key, revision))
        if result.rowcount != 1:
            raise PlanConflict('自习计划已在其他页面或设备更新，请刷新后再试。')
        if verified_exams is not None:
            # SQL 完成后才取考试发布锁，覆盖最终复核和提交。变化则由 get_db 回滚。
            from services.config_service import _config_file_lock
            from services.exam_cache_service import exam_semester
            from services.study_service import ExamsUnverified, ScheduleUnverified, verified_course_slots
            from services.urp_service import get_config, verified_exam_slots
            commit_guard.enter_context(_config_file_lock())
            if verified_course_slots(username, config) != verified_courses:
                raise ScheduleUnverified
            if (exam_semester(get_config(fresh=True)) != exam_semester(config)
                    or verified_exam_slots(username, config) != verified_exams):
                raise ExamsUnverified
    return dict(first=first, revision=revision + 1, slots=checked)
