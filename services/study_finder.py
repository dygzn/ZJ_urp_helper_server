"""仅推荐所选时段内未见课程或考试占用的教室，不保存查询条件。"""

from collections import Counter
from functools import lru_cache
from math import ceil, dist

from services.classroom_service import teaching_block
from services.study_service import _number


# 仙林校区。根据高德同一缩放级别的楼栋标注和比例尺，手工记录相对坐标（东、南为正）。
# https://ditu.amap.com/place/B0019090TN ，另参见 https://zj.njust.edu.cn/6905/list.htm 。
# 路口取近似值，连线表示主路方向，未测量实际出入口和楼内距离。
_DORMS = {
    'A': [(1278, 438), (1253, 382), (1220, 328), (1346, 410), (1325, 378), (1288, 340), (1270, 297)],
    'B': [(1105, 126), (1080, 74), (1035, 40), (1176, 96), (1170, 48), (1134, 23)],
    'C': [(785, 35), (790, 91), (769, 144), (756, 195), (740, -32), (716, 15), (696, 62),
          (681, 108), (663, 163)],
    'D': [(642, 436), (610, 392), (589, 344), (562, 302), (545, 250), (642, 240), (667, 292), (692, 331)],
}
_TEACHING = {'C': (985, 457), 'B': (1034, 533), 'A': (1076, 648)}
# 从宿舍区经操场和图书馆两侧绕行，到教学楼群周边的路口。
_WEST, _NORTH, _EAST = (747, 329), (884, 378), (1012, 350)
_SW, _SOUTH, _NE = (716, 432), (875, 540), (1150, 265)
_BY_B, _BY_A = (1098, 489), (1156, 588)
_PATHS = {
    'A': [(_NE, _EAST), (_BY_B,), (_BY_A,)],
    'B': [(_NE, _EAST), (_NE, _EAST, _BY_B)],
    'C': [(_WEST, _NORTH), (_WEST, _SW, _SOUTH)],
    'D': [(_WEST, _NORTH), (_SW, _SOUTH)],
}


def _floor(room):
    parts = _number(room[2])
    return parts[0] if parts and parts[0] else None


@lru_cache(maxsize=160)
def _metres(source, target):
    def length(points):
        return sum(dist(a, b) for a, b in zip(points, points[1:])) * 100 / 140

    destination = _TEACHING[target]
    if not source.startswith('宿'):
        return length((_TEACHING[source], destination))
    zone, index = source[1], int(source[2:] or 0)
    locations = _DORMS[zone]
    # 未指定单栋或地图未覆盖该楼号时用本区各栋平均路程。
    if 1 <= index <= len(locations):
        locations = [locations[index - 1]]
    return sum(min(length((origin, *path, destination)) for path in _PATHS[zone])
               for origin in locations) / len(locations)


def _travel(source, room):
    """从宿舍区、教学楼或前后课程到房间，返回平面距离和含上下楼的分钟数。"""
    if source is None:
        return None
    if source == room:
        return 0, 0
    target = teaching_block(room[1])
    if isinstance(source, tuple):
        if source[0] != room[0]:
            return None
        origin = teaching_block(source[1])
        floor = _floor(source) or 1
        if (source[1] and source[1] == room[1]) or (origin and origin == target):
            return 0, 1 + abs(floor - (_floor(room) or 1))
    else:
        origin, floor = source, 1
    if not target or not origin:
        return None
    metres = _metres(origin, target)
    stairs = floor - 1 + (_floor(room) or 1) - 1
    return metres, ceil(metres / 70) + stairs


def _choice(name, room, busy, start, end, prefs, previous, following, dorm, xianlin, source, target):
    level = _floor(room)
    upcoming = next((a for a, _ in busy if a >= end), None)
    legs = []
    route = []
    if xianlin and source:
        legs.append(_travel(source, room))
        route.append('上节课' if isinstance(source, tuple) else
                     source[1:] + ' 宿舍' if source.startswith('宿') else '教 ' + source)
    route.append(room[1] or name)
    if xianlin and target:
        legs.append(_travel(target, room))
        route.append('下节课' if isinstance(target, tuple) else target[1:] + ' 宿舍')
    distance = walk = None
    if legs and None not in legs:
        distance = round(sum(m for m, _ in legs) / 50) * 50
        walk = sum(t for _, t in legs)

    extra = 1 if upcoming is None else min(1, (upcoming - end) / 90)
    low = max(0, 1 - ((level or 4) - 1) / 6)
    score = (40 if 'low' in prefs else 10) * low + 10 * extra
    if xianlin:
        if walk is not None:
            effort = walk + sum(m for m, _ in legs) / 140
            score += (60 if 'walk' in prefs else 30) * max(0, 1 - effort / 45)
        for anchor, key in ((previous, 'previous'), (following, 'next')):
            if anchor and key in prefs:
                trip = _travel(anchor[2], room)
                if trip:
                    score += 35 * max(0, 1 - trip[1] / 15)
        if dorm and ('dorm' in prefs or 'return' in prefs):
            trip = _travel(dorm, room)
            if trip:
                score += 35 * max(0, 1 - trip[1] / 15)
    segment = dict(name=name, building=room[1], start=start, end=end)
    return score, dict(segments=[segment], distance=distance, walk=walk,
                       route=' → '.join(route) if walk is not None else '',
                       floor=level, next=upcoming, busy=[list(pair) for pair in busy])


def _choices(ctx, week, day, start, end, options):
    campus, prefs = options['campus'], set(options['preferences'])
    xianlin = '仙林' in campus and '高淳' not in campus
    if week not in ctx._coverage.get(campus, ()):
        return [], '该校区本周暂无排课记录，请换一个教学周。'
    buildings = options['buildings']
    aliases = {teaching_block(b) for b in buildings} - {''}
    floor, ceiling = options['floor'], options.get('maxFloor', 0)
    agenda = ctx._agenda.get((week, day), [])
    previous = max((e for e in agenda if e[1] <= start), key=lambda e: e[1], default=None)
    following = min((e for e in agenda if e[0] >= end), key=lambda e: e[0], default=None)
    building = options['dorm']
    if building and int(building[1:] or 0) > len(_DORMS[building[0]]):
        building = building[0]
    dorm = '宿' + building if building else None
    source = options['origin']
    if source in ('auto', 'previous'):
        near = previous and (start - previous[1] <= 120 or source == 'previous' or 'previous' in prefs)
        source = previous[2] if near else dorm
    elif source == 'dorm':
        source = dorm
    target = following[2] if following and (following[0] - end <= 120 or 'next' in prefs) else dorm

    candidates = []
    for name, room, busy in ctx._rooms(week, day, campus, ''):
        if buildings and room[1] not in buildings and teaching_block(room[1]) not in aliases:
            continue
        level = _floor(room)
        if (floor and level != floor) or (ceiling and (not level or level > ceiling)):
            continue
        # 每间候选教室必须覆盖整个个人空档，步行时间只用于排序。
        if any(a < end and start < b for a, b in busy):
            continue
        candidates.append(_choice(name, room, busy, start, end, prefs, previous, following,
                                  dorm, xianlin, source, target))
    if not candidates:
        return [], '没有符合条件且全程空闲的教室，请更换时段或放宽地点限制。'
    candidates.sort(key=lambda item: (-item[0], item[1]['segments'][0]['name']))
    return candidates, ''


def find_rooms(ctx, week, days, options):
    """按本人空档列出教室。同一天可以有多个空档，固定教室优先考虑可用天数。"""
    results = []
    frequency = Counter()
    scores = Counter()
    for day in days:
        spans = ctx.free_spans(week, day, options['start'], options['end'])
        if not spans:
            results.append(dict(day=day, choices=[], reason='这段时间已被课程、考试或短课间占用。'))
            continue
        day_rooms = set()
        for start, end in spans:
            candidates, reason = _choices(ctx, week, day, start, end, options)
            choices = []
            for score, choice in candidates:
                name = choice['segments'][0]['name']
                choices.append(choice)
                day_rooms.add(name)
                scores[name] += score
            results.append(dict(day=day, start=start, end=end, choices=choices, reason=reason))
        frequency.update(day_rooms)

    if 'fixed' in options['preferences'] and len(results) > 1:
        def priority(choice):
            name = choice['segments'][0]['name']
            return -frequency[name], -scores[name], name
        for result in results:
            result['choices'].sort(key=priority)
    return results
