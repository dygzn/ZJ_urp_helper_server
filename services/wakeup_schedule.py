"""把本学期按周的教务课表整理为 WakeUp 网页和 CSV 共用的上课安排。"""
import csv
import io
import re
from collections import defaultdict


_NUMERALS = {ch: i for i, ch in enumerate('一二三四五六七八九十', 1)}
_MAX_WEEK = 25
_MAX_PERIOD = 10  # 两校区现行作息均为十节


def _text(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ''
    return ' '.join(str(value).replace('\ufeff', '').replace('\x00', '').split())


def _number(text):
    if re.fullmatch(r'\d{1,2}', text):
        return int(text)
    return _NUMERALS.get(text, 0)


def _period(value):
    return _number(_text(value).removeprefix('第').removesuffix('节').strip())


def _week_text(weeks, *, urp=False):
    """仅合并实际连续的周或同一奇偶性的隔周，不填补停课周。"""
    parts = []
    i = 0
    while i < len(weeks):
        first = weeks[i]
        i += 1
        if i == len(weeks) or weeks[i] - first > (1 if urp else 2):
            parts.append(str(first))
            continue
        step = weeks[i] - first
        while i < len(weeks) and weeks[i] - weeks[i - 1] == step:
            i += 1
        suffix = '' if step == 1 else ('单' if first % 2 else '双')
        parts.append(f'{first}-{weeks[i - 1]}{suffix}')
    return (',' if urp else '、').join(parts)


def build_wakeup_rows(schedule: dict) -> list[dict]:
    """只按导入所需字段合并同一时段，不传递账号、事件标识等元数据。"""
    if not isinstance(schedule, dict):
        return []
    grouped = defaultdict(set)
    for key, courses in schedule.items():
        week = _number(_text(key))
        if not 1 <= week <= _MAX_WEEK or not isinstance(courses, list):
            continue
        for course in courses:
            if not isinstance(course, dict) or any(
                course.get(k) in ('exam', 'study') for k in ('kind', 'source', 'type')
            ):
                continue
            name = _text(course.get('课程名'))
            weekday = re.sub(r'^(?:星期|周|礼拜)\s*', '', _text(course.get('星期')))
            day = 7 if weekday in ('日', '天') else _number(weekday)
            start = _period(course.get('节次'))
            end = start + _period(course.get('节数', 1)) - 1
            if not name or not 1 <= day <= 7 or not 1 <= start <= end <= _MAX_PERIOD:
                continue
            teacher = _text(course.get('教师')) or '无'
            location = _text(course.get('位置')) or ''.join(
                _text(course.get(field)) for field in ('校区', '教学楼', '教室')
            ) or '无'
            grouped[day, start, end, name, teacher, location].add(week)

    rows = []
    for (day, start, end, name, teacher, location), week_set in sorted(grouped.items()):
        weeks = sorted(week_set)
        rows.append({
            'name': name, 'day': day, 'start': start, 'end': end, 'teacher': teacher,
            'location': location, 'week_text': _week_text(weeks),
            'urp_weeks': _week_text(weeks, urp=True) + '周',
        })
    return rows


def _csv_text(value):
    # 下载后可能被电子表格软件打开。CSV 引号本身不能阻止公式求值。
    return "'" + value if value.startswith(tuple('=+-@＝＋－＠')) else value


def wakeup_csv(rows: list[dict]) -> bytes:
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['课程名称', '星期', '开始节数', '结束节数', '老师', '地点', '周数'])
    for row in rows:
        writer.writerow([
            _csv_text(row['name']), row['day'], row['start'], row['end'],
            _csv_text(row['teacher']), _csv_text(row['location']), row['week_text'],
        ])
    # 安卓版按首格“课程名称”校验模板，避免 BOM 混入表头。
    return output.getvalue().encode('utf-8')
