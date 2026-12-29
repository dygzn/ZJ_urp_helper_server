"""从收录的原始课表中推算连续自习方案。时间用北京时间当天的分钟数表示。"""

import re
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
from functools import lru_cache
from itertools import accumulate

from services.classroom_service import _index, course_slot, exam_slots, period_minutes, room_identity, room_parts
from services.personal_schedule_service import CHINA
from services.urp_service import get_exams, is_calendar_cache_stale, read_raw_schedule


def _merge(spans):
    """两次排课间的短课间不能作为自习窗口，午休和晚餐时段可以。"""
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + 15:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _occupied(mask, clocks):
    spans = []
    while mask > 0:
        bit = (mask & -mask).bit_length() - 1
        spans.append(clocks[bit // 10][bit % 10])
        mask &= mask - 1
    return _merge(spans)


_FLOOR_CAP = 8
_FLOOR_UNIT = 100


@lru_cache(maxsize=4096)
def _number(room):
    match = re.search(r'([0-9]{3,4})(?![0-9])', room)
    return divmod(int(match[1]), _FLOOR_UNIT) if match else None


def _distance(a, b):
    """无地图，仅按房号相似程度估计换室代价，分值不表示米数。"""
    if not a or not b or a == b:
        return 0
    if a[0] != b[0]:
        return 10000
    if not a[1] or a[1] != b[1]:
        return 1000
    x, y = _number(a[2]), _number(b[2])
    if not x or not y:
        return 100
    return 1 + abs(x[1] - y[1]) + min(_FLOOR_CAP, abs(x[0] - y[0])) * _FLOOR_UNIT


def _room_profile(points):
    """楼层代价固定时，房号 x 到 y 的最优前驱只需比较左右各一个。"""
    points.sort()
    numbers = [x for x, _ in points]
    # x <= y 时最小化 cost - x，x > y 时最小化 cost + x。保留完整同分顺序。
    left = list(accumulate(((r[0] - x, *r[1:]) for x, r in points), min))
    right = list(accumulate(((r[0] + x, *r[1:]) for x, r in reversed(points)), min))

    def candidates(y):
        split = bisect_right(numbers, y)
        if split:
            yield left[split - 1][-1]
        if split < len(numbers):
            yield right[-1 - split][-1]

    return min(rank[0] for _, rank in points), candidates


class _TransferIndex:
    """同一换室时刻共享前驱索引，只筛选可能最优的前驱，最终仍按 _distance 计分。"""
    def __init__(self, paths, locations):
        self.items = list(paths.items())
        self.best = {}
        groups = defaultdict(list)
        for i, (name, state) in enumerate(self.items):
            room = locations[name]
            # 序号对应原有 dict 的遍历顺序，不能用路径或教室名代替。
            rank = (*state[:3], i)
            number = _number(room[2])
            keys = [room[:1], room[:2], room]
            if not number:
                keys.append((*room[:2], None))
            for key in keys:
                if key not in self.best or rank < self.best[key]:
                    self.best[key] = rank
            if not room[1] or not number:
                continue
            floor, x = number
            groups[room[:2], floor].append((x, rank))
            groups[room[:2], None].append((x, rank))
        self.profiles = {key: _room_profile(points) for key, points in groups.items()}
        self.by_target_floor = {}

    def _floors(self, zone, floor):
        # min(楼差, 上限) 可拆成整栋统一按上限计分，以及未封顶的各楼层。
        # 整栋最优若来自近楼层，按实际楼差重算只会更优。
        cost, profile = self.profiles[zone, None]
        bounds = [(cost + _FLOOR_CAP * _FLOOR_UNIT, profile)]
        for f in range(floor - _FLOOR_CAP + 1, floor + _FLOOR_CAP):
            if (zone, f) in self.profiles:
                cost, profile = self.profiles[zone, f]
                bounds.append((cost + abs(floor - f) * _FLOOR_UNIT, profile))
        # 末两位房号的距离最多 99，无法抵消多出的一整层代价。
        limit = min(cost for cost, _ in bounds) + _FLOOR_UNIT
        return [profile for cost, profile in bounds if cost < limit]

    def candidates(self, target):
        # 跨楼、无房号和同址分别是固定代价。同校区最优若就在目标楼内，
        # 实际代价只会更低，因此无需再选一个别楼的前驱。
        zone = target[:2]
        keys = [target[:1], target]
        number = _number(target[2])
        keys.append((*zone, None) if number else zone)
        indices = {self.best[k][-1] for k in keys if k in self.best}
        if number and (zone, None) in self.profiles:
            floor, y = number
            if (zone, floor) not in self.by_target_floor:
                self.by_target_floor[zone, floor] = self._floors(zone, floor)
            for profile in self.by_target_floor[zone, floor]:
                indices.update(profile(y))
        return (self.items[i] for i in sorted(indices))


def _transfer(windows, locations, start, end, before, after):
    # 在每间教室可用区间的右端换室。状态是到达该时刻、离开该房间的最短路径。
    # 仅尝试能延长覆盖的区间，因而时刻严格递增，不会在重叠窗口间循环。
    paths = defaultdict(dict)
    paths[start][None] = (0, 0, 0, ())
    for at in sorted({start, *(stop for _, stop, _ in windows if stop < end)}):
        if at not in paths:
            continue
        targets = [(stop, name) for begin, stop, name in windows if begin <= at < stop]
        # 只有两侧都较多时才值得建立索引。首段和可选去处很少的时刻直接枚举。
        index = _TransferIndex(paths[at], locations) if len(paths[at]) > 16 and len(targets) > 8 else None
        for stop, name in targets:
            target = locations[name]
            best = paths[stop].get(name)
            predecessors = index.candidates(target) if index else paths[at].items()
            onward = _distance(target, after) if stop == end else 0
            for previous, (cost, count, first_stop, path) in predecessors:
                origin = locations[previous] if previous else before
                if previous and (origin[0] != target[0] or
                                 (not target[0] and (not target[1] or target[1] != origin[1]))):
                    continue
                score = cost + _distance(origin, target) + onward
                # 距离相等时优先少换教室、尽量延长首段。
                rank = (score, count + 1, first_stop if count else -stop)
                if best is None or rank < best[:3]:
                    best = (*rank, path + ((at, stop, name),))
                    paths[stop][name] = best
    if not paths[end]:
        return []
    path = min(paths[end].values())[-1]
    return [dict(name=name, start=a, end=b) for a, b, name in path]


class ScheduleUnverified(Exception):
    pass


def _course_times(schedule, periods):
    """按教务节次计算占用。无教室的课程也占用本人时间。"""
    for key, courses in schedule.items():
        if not isinstance(courses, list) or not re.fullmatch(r'[1-9]|1[0-9]|2[0-5]', str(key)):
            raise ScheduleUnverified
        for course in courses:
            slot = course_slot(course)
            if not slot:
                raise ScheduleUnverified
            day, first, last = slot
            yield int(key), day, periods[first - 1][0], periods[last - 1][1], room_parts(course)


def verified_course_slots(username, config):
    """本项目只有非空、按周解析的原课表可确认；缺失和过期也会被读取为 {}。"""
    try:
        raw = read_raw_schedule(username, config)
        return list(_course_times(raw, period_minutes(username))) or None
    except (ScheduleUnverified, OSError, ValueError, TypeError):
        return None


def _agenda(config, username, verified=None, courses=None):
    entries = defaultdict(list)
    exams = defaultdict(list)
    if courses is None:
        # 普通教室目录可在用户还未更新课表时查看，不据此生成自习。
        courses = verified_course_slots(username, config) or []
    for week, day, start, end, room in courses:
        entries[week, day].append((start, end, room))
    if verified is None and not is_calendar_cache_stale(username, 'exams', config):
        verified = exam_slots(get_exams(username))
    if verified is not None:
        for week, day, start, end, room in verified:
            entries[week, day].append((start, end, None))
            if room:
                exams[week, day, room_identity(room)].append((start, end))
    return entries, exams, bool(courses)


def _gaps(start, end, occupied):
    cursor = start
    for a, b in occupied:
        if a >= end:
            break
        if cursor < a:
            yield cursor, a
        cursor = max(cursor, b)
    if cursor < end:
        yield cursor, end


def _reason(room, before, after):
    for nearby, label in ((before, '上一节课'), (after, '下一节课')):
        if nearby and nearby == room:
            return f'与{label}同一教室'
    for nearby, label in ((before, '上一节课'), (after, '下一节课')):
        if nearby and room[1] and room[:2] == nearby[:2]:
            return f'与{label}同楼，按房号就近推荐'
    return '整段未见排课'


class StudyContext:
    def __init__(self, snapshot, agenda, periods):
        self._breaks = [(a[1], b[0]) for a, b in zip(periods, periods[1:]) if 0 < b[0] - a[1] <= 15]
        self.updated_at = snapshot['updated_at']
        self.available_weeks = list(snapshot['available_weeks'])
        self._agenda, self._own_exams, self.has_courses = agenda
        self._exams = snapshot['exams']
        self._locations = snapshot['locations']
        self._occupancy = snapshot['occupancy']
        self.total = len(self._locations)
        self._clocks = snapshot['clocks']
        self._busy = {}
        self._coverage = {campus: set(weeks) for campus, weeks in snapshot['coverage'].items()}
        self.campuses = list(snapshot['campuses'])
        self.buildings = {campus: list(names) for campus, names in snapshot['buildings'].items()}

    def _room_events(self, week, day, campus='', building=''):
        own = defaultdict(list)
        for a, b, room in self._agenda.get((week, day), []):
            if room:
                own[room_identity(room)].append((a, b))
        key = f'{week}-{day}'
        for name, room in self._locations.items():
            if (campus and campus != room[0]) or (building and building != room[1]):
                continue
            mask = self._occupancy.get(name, {}).get(key, 0)
            if mask not in self._busy:
                self._busy[mask] = _occupied(mask, self._clocks)
            # 只按掩码复用课程。考试和本人刚更新的记录必须按教室单独合并。
            courses = self._busy[mask]
            identity = room_identity(room)
            if identity in own:
                courses = _merge(courses + own[identity])
            exams = self._exams.get(name, {}).get(key, ())
            personal = self._own_exams.get((week, day, identity))
            if personal:
                exams = exams + tuple(personal)
            covered = name in self._occupancy and week in self._coverage[room[0]]
            yield name, room, courses, exams, covered

    def room_catalog(self):
        return [dict(name=name, campus=room[0], building=room[1]) for name, room in self._locations.items()]

    def room_statuses(self, week, day, start, end):
        """仅判断所选节次的占用。只有考场记录的教室或周次不推断空闲。"""
        def overlaps(spans):
            return any(a < end and start < b for a, b in spans)

        return [dict(name=name, campus=room[0], building=room[1], course=overlaps(courses),
                     exam=overlaps(exams), covered=covered)
                for name, room, courses, exams, covered in self._room_events(week, day)]

    def _rooms(self, week, day, campus, building):
        for name, room, courses, exams, covered in self._room_events(week, day, campus, building):
            if covered:
                busy = _merge(courses + [tuple(span) for span in exams]) if exams else courses
                yield name, room, busy

    def free_spans(self, week, day, start, end):
        """从请求范围扣除本人课程、考试和短课间，保留所有剩余区间。"""
        agenda = self._agenda.get((week, day), ())
        occupied = _merge((a, b) for a, b, _ in agenda)
        return [(a, b) for a, b in _gaps(start, end, occupied)
                if not any(x <= a and b <= y for x, y in self._breaks)]

    def available_spans(self, week, day, start, end, campus, building, selected_room=None):
        """在个人空档内取实际可用教室的并集，换室仍由 plan 选择路线。"""
        free = self.free_spans(week, day, start, end)
        if not free:
            return []
        zones = defaultdict(set)
        for name, room, busy in self._rooms(week, day, campus, building):
            if selected_room and selected_room != name:
                continue
            zone = (room[0], '') if room[0] else ('', room[1] or name)
            for a, b in free:
                zones[zone].update(_gaps(a, b, busy))

        spans = []
        for windows in zones.values():
            merged = []
            for a, b in sorted(windows):
                if merged and a <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
                else:
                    merged.append((a, b))
            spans.extend(merged)
        last = start
        usable = []
        for a, b in sorted(set(spans), key=lambda pair: (pair[0], -pair[1])):
            a = max(a, last)
            if a < b and not any(x <= a and b <= y for x, y in self._breaks):
                usable.append((a, b))
                last = b
        return usable

    def generate(self, week, start, end, campus, building):
        return [dict(day=day, start=a, end=b, campus=campus, building=building)
                for day in range(1, 8)
                for a, b in self.available_spans(week, day, start, end, campus, building)]

    def plan(self, week, day, start, end, campus='', building='', selected_room=None):
        if not (1 <= week <= 25 and 1 <= day <= 7 and 0 <= start < end <= 1440):
            raise ValueError('自习日期或时间超出范围')
        free = self.free_spans(week, day, start, end)
        if not free:
            short_break = any(a <= start and end <= b for a, b in self._breaks)
            reason = '所选时间仅包含短课间' if short_break else '与本人课程或考试冲突，无可用空档'
            return dict(segments=[], rooms=[], conflict=not short_break, reason=reason)
        if free == [(start, end)]:
            return self._whole(week, day, start, end, campus, building, selected_room)
        segments = []
        for a, b in self.available_spans(week, day, start, end, campus, building, selected_room):
            part = self._whole(week, day, a, b, campus, building, selected_room)
            segments.extend(part['segments'])
        return dict(segments=segments, rooms=[], conflict=True,
                    reason='已避开课程和考试' if segments else '剩余空档没有可用教室')

    def _whole(self, week, day, start, end, campus, building, selected_room):
        """为已排除个人占用的一段连续空档匹配教室。"""
        agenda = self._agenda.get((week, day), [])
        result = dict(segments=[], rooms=[], conflict=False, reason='')
        if week not in self.available_weeks or (campus and week not in self._coverage.get(campus, ())):
            result['reason'] = '所选校区本周暂无排课记录' if campus else '本周暂无排课记录'
            return result
        if selected_room:
            for name, _, busy in self._rooms(week, day, campus, building):
                if name == selected_room and not any(a < end and start < b for a, b in busy):
                    result['segments'] = [dict(name=name, start=start, end=end)]
                    return result
            result['reason'] = '所选教室已占用或缺少排课数据，请重新选教室'
            return result
        before = max(((b, room) for _, b, room in agenda if room and 0 <= start - b <= 120),
                     default=(None, None))[1]
        after = min(((a, room) for a, _, room in agenda if room and 0 <= a - end <= 120),
                    default=(None, None))[1]
        windows, choices = [], []
        for name, room, busy in self._rooms(week, day, campus, building):
            cursor = start
            for a, b in busy:
                if a >= end:
                    break
                if cursor < a:
                    windows.append((cursor, a, name))
                cursor = max(cursor, b)
            if cursor == start:
                distance = _distance(before, room) + _distance(room, after)
                upcoming = next((a for a, _ in busy if a >= end), 1440)
                choices.append((distance, -upcoming, name))
            elif cursor < end:
                windows.append((cursor, end, name))

        if choices:
            result['rooms'] = [
                dict(name=name, next=-negative if negative != -1440 else None,
                     reason=_reason(self._locations[name], before, after))
                for _, negative, name in sorted(choices)
            ]
            first = result['rooms'][0]
            result['segments'] = [dict(name=first['name'], start=start, end=end)]
            result['reason'] = first['reason']
        else:
            segments = _transfer(windows, self._locations, start, end, before, after)
            result['segments'] = segments
            result['reason'] = (f'全程需换 {len(segments) - 1} 次教室，按楼栋、楼层和房号估算'
                                if segments else '没有可覆盖整个时段的同校区方案')
        return result


class ExamsUnverified(Exception):
    pass


def plan_exams(user, config):
    from services import urp_service
    username = user['username']
    slots = urp_service.verified_exam_slots(username, config)
    if slots is None:
        try:
            urp_service.update_daily_exams(user, ensure_cache=True)
        except Exception as exc:
            raise ExamsUnverified from exc
        slots = urp_service.verified_exam_slots(username, config)
    if slots is None:
        raise ExamsUnverified
    return slots


def plan_calendar(user, config):
    courses = verified_course_slots(user['username'], config)
    if courses is None:
        raise ScheduleUnverified
    return plan_exams(user, config), courses


def study_context(config, username, verified=None, courses=None):
    periods = period_minutes(username)
    return StudyContext(_index(config, datetime.now(CHINA)), _agenda(config, username, verified, courses), periods)


def resolve_study_week(ctx, week, slots, *, preserve=()):
    """每个连续空档单独找教室。用户在同一空档内换教室仍算一次自习。"""
    entries, skipped, usable = [], [], []
    for slot in slots:
        day, start, end = slot['day'], slot['start'], slot['end']
        place = slot['campus'], slot['building'], slot.get('room')
        matched = []
        for a, b in ctx.available_spans(week, day, start, end, *place):
            parts = ctx.plan(week, day, a, b, *place)['segments']
            if parts:
                matched.append((a, b, parts))
        if not matched:
            reason = '没有可用教室' if ctx.free_spans(week, day, start, end) else '课程、考试或短课间已占满该时段'
            skipped.append(dict(day=day, start=start, end=end, reason=reason))
            if slot in preserve:
                usable.append(slot)
        for a, b, parts in matched:
            usable.append(dict(slot, start=a, end=b))
            entries.extend(dict(part, day=day, week=week) for part in parts)
    return dict(entries=entries, week=week, skipped=skipped, slots=usable, adjusted=usable != slots)


def saved_study_entries(username, config, first_week, last_week, *, next_after=None):
    """一次读取账号偏好与占用索引，按实际收录周次生成，不改动教务缓存。"""
    from services.study_plan_service import read_plan

    saved = read_plan(username, config)
    weeks = saved.get('weeks', {})
    if not saved['slots'] and not any(weeks.values()):
        return []
    # 首页、课表和导出均只读。无法核验时保留选择，但不生成待执行的自习。
    from services import urp_service
    courses = verified_course_slots(username, config)
    exams = urp_service.verified_exam_slots(username, config)
    if courses is None or exams is None:
        if next_after is not None:
            raise ScheduleUnverified if courses is None else ExamsUnverified
        return []
    ctx = study_context(config, username, exams, courses)
    entries = []
    for week in ctx.available_weeks:
        if first_week <= week <= last_week:
            slots = weeks.get(str(week), saved['slots'])
            week_entries = resolve_study_week(ctx, week, slots)['entries']
            entries.extend(week_entries)
            # 首页需同时保留正在进行的自习和下一项。跳过无数据或整周冲突的周次。
            if next_after is not None and any(
                    (week, item['day'], item['start']) > next_after for item in week_entries):
                break
    return entries
