"""把本学期的教务课表和考试整理为 WakeUp 网页和 CSV 共用的安排。"""
import csv
import io
import re
import unicodedata
from collections import defaultdict


_NUMERALS = {ch: i for i, ch in enumerate('一二三四五六七八九十', 1)}
_MAX_WEEK = 25
_MAX_PERIOD = 10  # 两校区现行作息均为十节
_EXAM_RANGE = re.compile(r'([01]?\d|2[0-3]):([0-5]\d)\s*[-—–~至]\s*([01]?\d|2[0-3]):([0-5]\d)')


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


def _weekday(value):
    day = re.sub(r'^(?:星期|周|礼拜)\s*', '', _text(value))
    return 7 if day in ('日', '天') else _number(day)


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
            day = _weekday(course.get('星期'))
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


def build_wakeup_exam_rows(exams: list, period_times: dict) -> tuple[list[dict], int]:
    """考试仅占用当周相交的节次。课表无法表达分钟，原始起止时间写在标题中。"""
    rows = {}
    skipped = 0
    for exam in exams:
        if not isinstance(exam, dict):
            skipped += 1
            continue

        def field(en, zh):
            return _text(exam.get(en)) or _text(exam.get(zh))

        week = _number(field('week', '考试周次').removeprefix('第').removesuffix('周').strip())
        day = _weekday(field('day', '考试星期'))
        clock = _EXAM_RANGE.fullmatch(unicodedata.normalize('NFKC', field('time', '考试时间')))
        if not clock or not 1 <= week <= _MAX_WEEK or not 1 <= day <= 7:
            skipped += 1
            continue
        h1, m1, h2, m2 = map(int, clock.groups())
        start, end = (h1, m1), (h2, m2)
        # 与日程表周视图一致，仅边界相接的课时不算相交。
        periods = [i for i, (begin, finish) in period_times.items() if start < finish and end > begin]
        if end <= start or not periods:
            skipped += 1
            continue

        session = field('exam_name', '考试名')
        subject = field('course', '课程') or session or '未命名考试'
        name = f'【考试】{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d} {subject}'
        teacher = session if session and session != subject else '无'
        location = field('location', '位置') or (
            field('campus', '校区') + field('building', '教学楼') + field('room', '教室')
        )
        seat = field('seat', '座位号')
        if seat and seat not in ('无', '-', '--'):
            location = ' · '.join(filter(None, (location, f'座位 {seat}')))
        location = location or '无'
        rows[week, day, start, end, name, teacher, location] = {
            'name': name, 'day': day, 'start': min(periods), 'end': max(periods),
            'teacher': teacher, 'location': location, 'week_text': str(week),
            'urp_weeks': f'{week}周', 'is_exam': True,
        }
    return [rows[key] for key in sorted(rows)], skipped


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
