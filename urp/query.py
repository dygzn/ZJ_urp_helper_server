import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from functools import wraps
from html.parser import HTMLParser
from datetime import date

import requests
import urllib3
from bs4 import BeautifulSoup
from urllib.parse import urlsplit
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from urp.login import (
    URPSessionExpiredError,
    _LOGIN_REDIRECT_RE,
    _SESSION_EXPIRED_TEXT_RE,
    _http_origin,
    _looks_like_urp_login_page,
    _request_timeout,
    _request_with_origin_guard,
    _response_text,
)
from services.temporary_session_service import user_data_file, current_temporary_session
from services.config_service import get_urp_routing, normalize_urp_url, save_json_file
from services.urp_transport import configure_urp_transport
from urp.session_store import load_user_cookies

# 共享请求头（评教相关）
_EVAL_HEADERS_BASE = {
    'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36 Edg/137.0.0.0",
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.8,zh-TW;q=0.7,zh-HK;q=0.5,en-US;q=0.3,en;q=0.2',
    'Accept-Encoding': 'gzip, deflate, br',
    'Content-Type': 'application/x-www-form-urlencoded',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1',
    'Priority': 'u=4',
}


class GradePageError(RuntimeError):
    def __init__(self, message=None, *, page_type='unrecognized_page', body_bytes=None, session_expired=False):
        super().__init__(message or '教务系统未返回有效的成绩页面，请稍后重试。')
        self.page_type = page_type
        self.body_bytes = body_bytes
        self.session_expired = session_expired


class GradeAccessDeniedError(RuntimeError):
    code = 'GRADE_ACCESS_DENIED'

    def __init__(self):
        super().__init__('教务系统拒绝访问，当前账号无权查询该成绩。')


_GRADE_ACCESS_DENIED_RE = re.compile(
    r'(?:没有|未获(?:得)?|无)(?:本次|该|相关)?(?:成绩|绩点)?(?:查询|查看|访问|操作)?(?:成绩|绩点)?的?(?:权限|资格)'
    r'|(?:无权|不允许|禁止|拒绝)(?:访问|查询|查看)|访问被拒绝'
    r'|accessdenied|403forbidden', re.I,
)


class GradeEvaluationRequiredError(RuntimeError):
    code = 'EVALUATION_REQUIRED'

    def __init__(self, message=None):
        super().__init__(
            message or '教学评估尚未完成，暂时无法查看成绩。请先在本站“教学评估”或学校教务系统完成评估，再重新查询。'
        )


_GRADE_EVALUATION_REQUIRED_RE = re.compile(
    r'(?:(?:没有|尚未|未)(?:完成|进行)(?:教学)?(?:评估|评教)[，,、\s]*(?:不能|无法|暂不能)(?:查看|查询)成绩'
    r'|(?:请先|先)完成(?:教学)?(?:评估|评教)[，,、\s]*(?:再|后|才能|方可)?(?:查看|查询)成绩)'
)


_EMPTY_GRADE_RE = re.compile(
    r'(?:暂无|没有|未找到|未查询到|查无|无)(?:任何|相关|符合条件的)?(?:不及格|补考|考试|课程|学分)?'
    r'(?:成绩|绩点|记录|数据|场次)(?!查询权限|权限)|没有找到匹配的记录|共\s*0\s*条|No items found', re.I
)
_GENERIC_REDIRECT_RE = re.compile(
    r'(?:(?:window|top|parent|self)\.)?location(?:\.href)?\s*=|location\.replace\s*\(|<meta[^>]+http-equiv\s*=\s*["\']?refresh["\']?',
    re.I,
)


def _response_body_bytes(response, html):
    content = getattr(response, 'content', None)
    if isinstance(content, (bytes, bytearray)):
        return len(content)
    return len((html or '').encode('utf-8'))


def _require_grade_content(soup, recognized, *, page_type='unrecognized_page'):
    if not recognized and not _EMPTY_GRADE_RE.search(soup.get_text(strip=True)):
        raise GradePageError(page_type=page_type, body_bytes=getattr(soup, '_urp_body_bytes', None))


class _GradeTableClosures(HTMLParser):
    """从原文跟踪表格嵌套，只认可实际闭合的成绩表。"""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.closed = 0

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.stack.append('displayTag' in (dict(attrs).get('class') or '').split())

    def handle_endtag(self, tag):
        if tag == 'table' and self.stack and self.stack.pop():
            self.closed += 1


def _check_grade_markup(soup, html, *, failed_records=False):
    # BeautifulSoup 会自动补全被截断的标签，须检查原始响应中的必需结束标签。
    markup = re.sub(r'<!--.*?-->|<script\b[^>]*>.*?</script\s*>', '', html, flags=re.I | re.S)
    for tag in ('table', 'select', 'script'):
        if len(re.findall(fr'<{tag}\b', markup, re.I)) > len(re.findall(fr'</{tag}\s*>', markup, re.I)):
            if tag == 'table' and failed_records:
                # 学校的不及格记录页缺少外层布局表的结束标签。必须同时拿到
                # 尚未通过和曾未通过两张完整数据表，随后仍逐表验证表头和课程行。
                tables = _GradeTableClosures()
                tables.feed(html)
                tables.close()
                if tables.closed >= 2 and not any(tables.stack):
                    continue
            raise GradePageError(page_type='truncated_grade_page', body_bytes=soup._urp_body_bytes)


_COURSE_NO_HEADERS = ('课程号', '课程代码', '课程编号', '课程编码')
_COURSE_SEQ_HEADERS = ('课序号', '课序')
_COURSE_NAME_HEADERS = ('课程名', '课程名称', '中文课程名')
_CREDIT_HEADERS = ('学分',)
_SCORE_HEADERS = ('成绩', '总成绩', '总评成绩', '综合成绩', '考试成绩')
_EXAM_TIME_HEADERS = ('考试时间',)


def _normalize_table_header(value):
    return re.sub(r'[\s\xa0]+', '', value or '')


def _clean_table_text(cell):
    return cell.get_text(strip=True).replace('\xa0', ' ').strip()


def _parse_cell_span(cell, attr):
    raw = str(cell.get(attr) or '').strip()
    return int(raw) if raw.isdigit() and int(raw) > 1 else 1


def _find_first_header(headers, candidates):
    for name in candidates:
        if name in headers:
            return headers.index(name)
    return None


def _match_grade_header_row(row):
    headers = []
    for cell in row.find_all(['td', 'th'], recursive=False):
        label = _normalize_table_header(cell.get_text(' ', strip=True))
        span = _parse_cell_span(cell, 'colspan')
        headers.extend([label] + [''] * (span - 1))
    if not headers:
        return None
    course_idx = _find_first_header(headers, _COURSE_NAME_HEADERS)
    credit_idx = _find_first_header(headers, _CREDIT_HEADERS)
    score_idx = _find_first_header(headers, _SCORE_HEADERS)
    if course_idx is None or credit_idx is None or score_idx is None:
        return None
    return {
        'headers': headers,
        'course_name': course_idx,
        'credit': credit_idx,
        'score': score_idx,
        'course_no': _find_first_header(headers, _COURSE_NO_HEADERS),
        'course_seq': _find_first_header(headers, _COURSE_SEQ_HEADERS),
        'exam_time': _find_first_header(headers, _EXAM_TIME_HEADERS),
    }


def _extract_headered_grade_rows(soup, rows, spec, *, include_exam_time=False):
    header_len = len(spec['headers'])
    course_idx = spec['course_name']
    credit_idx = spec['credit']
    score_idx = spec['score']
    course_no_idx = spec['course_no']
    course_seq_idx = spec['course_seq']
    exam_time_idx = spec['exam_time']

    parsed = []
    for item in rows:
        if _match_grade_header_row(item) is not None:
            continue
        if item.find('th', recursive=False) and not item.find('td', recursive=False):
            continue
        td_cells = item.find_all('td', recursive=False)
        if not td_cells:
            continue
        cells = [_clean_table_text(cell) for cell in td_cells]
        if not cells or not any(cells) or (len(cells) == 1 and _EMPTY_GRADE_RE.search(cells[0])):
            continue
        if len(cells) != header_len or not cells[course_idx]:
            raise GradePageError(page_type='incomplete_course_row', body_bytes=getattr(soup, '_urp_body_bytes', None))

        course_no = cells[course_no_idx] if course_no_idx is not None else ''
        course_seq = cells[course_seq_idx] if course_seq_idx is not None else ''
        if include_exam_time:
            value = {
                '课程名': cells[course_idx],
                '成绩': cells[score_idx],
                '学分': cells[credit_idx],
                '考试时间': cells[exam_time_idx] if exam_time_idx is not None else '',
                'course_no': course_no,
                'course_seq': course_seq,
            }
        else:
            value = {
                '课程名': cells[course_idx],
                '学分': cells[credit_idx],
                '成绩': cells[score_idx],
                'course_no': course_no,
                'course_seq': course_seq,
            }
        parsed.append(value)
    return parsed


def _parse_grade_courses(soup, *, page_type, table=None, include_exam_time=False, fallback_layout=None):
    candidate_tables = [table] if table is not None else soup.find_all('table')
    courses = []
    matched_header_table = False

    for candidate in candidate_tables:
        direct_rows = [r for r in candidate.find_all('tr') if r.find_parent('table') is candidate]
        for idx, row in enumerate(direct_rows):
            spec = _match_grade_header_row(row)
            if spec is not None:
                matched_header_table = True
                courses.extend(_extract_headered_grade_rows(
                    soup, direct_rows[idx + 1:], spec, include_exam_time=include_exam_time,
                ))
                break

    if matched_header_table:
        return courses

    if fallback_layout is not None:
        min_cols, course_idx, credit_idx, score_idx, exam_time_idx = fallback_layout
        rows = (
            [r for r in table.find_all('tr') if r.find_parent('table') is table]
            if table is not None else soup.find_all('tr')
        )
        for row in rows:
            cols = row.find_all('td', recursive=False)
            if len(cols) < min_cols or any(col.find('table') for col in cols):
                continue
            course_name = _clean_table_text(cols[course_idx])
            credit = _clean_table_text(cols[credit_idx])
            score = _clean_table_text(cols[score_idx])
            if not course_name or course_name in {'课程名', '课程名称', '中文课程名', '课序号', '课序'}:
                continue
            if credit in {'学时', '学分'} and score in {'学分', '考试成绩', '总成绩', '成绩'}:
                continue
            # 缺少可信表头时无法区分序号/代码与课程号/课序号，保持为空串不猜测。
            if include_exam_time:
                courses.append({
                    '课程名': course_name,
                    '成绩': score,
                    '学分': credit,
                    '考试时间': _clean_table_text(cols[exam_time_idx]) if exam_time_idx is not None else '',
                    'course_no': '',
                    'course_seq': '',
                })
            else:
                courses.append({
                    '课程名': course_name,
                    '学分': credit,
                    '成绩': score,
                    'course_no': '',
                    'course_seq': '',
                })

    if courses:
        return courses

    scope = table if table is not None else soup
    if not _EMPTY_GRADE_RE.search(scope.get_text(strip=True)):
        raise GradePageError(page_type=page_type, body_bytes=getattr(soup, '_urp_body_bytes', None))
    return []


def _require_course_table(soup, courses, *, page_type, table=None):
    if courses:
        return
    courses.extend(_parse_grade_courses(soup, page_type=page_type, table=table))


def _semester_tables(soup):
    """每个学期只接受下一个锚点之前的成绩表或明确空提示。"""
    anchors = soup.find_all('a', attrs={'name': re.compile('学年|学期')})
    _require_grade_content(soup, anchors, page_type='missing_semesters')
    tables = {}
    for anchor in anchors:
        name = anchor['name'].strip()
        empty = False
        for elem in anchor.next_elements:
            if elem.name == 'a' and elem.get('name'):
                break
            if elem.name == 'table' and elem.get('id') == 'user' and 'displayTag' in elem.get('class', []):
                tables[name] = elem
                break
            if elem.name is None and elem.parent.name not in ('script', 'style') and _EMPTY_GRADE_RE.search(elem):
                empty = True
        if name not in tables:
            if not empty:
                raise GradePageError(page_type='missing_semester_table', body_bytes=soup._urp_body_bytes)
            tables[name] = None
    return tables


def _parse_grade_page(html, *, current=False, body_bytes=None):
    """教务系统会以 HTTP 200 返回评估限制提示，须在判断空成绩之前识别。"""
    if body_bytes is None:
        body_bytes = len((html or '').encode('utf-8'))
    if not (html or '').strip():
        raise GradePageError(page_type='empty_body', body_bytes=body_bytes)
    soup = BeautifulSoup(html, 'html.parser')
    soup._urp_body_bytes = body_bytes
    text = soup.get_text(strip=True)
    if ('评估' in html or '评教' in html) and _GRADE_EVALUATION_REQUIRED_RE.search(text):
        raise GradeEvaluationRequiredError()
    # 部分教务错误页只用 alert 展示拒绝信息，正文为空。
    alerts = [message for script in soup.find_all('script')
              for message in re.findall(r'''alert\s*\(\s*["']([^"']+)["']''', script.string or '', re.I)]
    if any(_GRADE_ACCESS_DENIED_RE.search(re.sub(r'\s+', '', value)) for value in [text, *alerts]):
        raise GradeAccessDeniedError()
    if soup.find('input', attrs={'type': re.compile(r'^password$', re.I)}) or soup.find(
        'form', attrs={'name': re.compile(r'^loginForm$', re.I)}
    ):
        raise GradePageError(page_type='login_form', body_bytes=body_bytes, session_expired=True)
    if _SESSION_EXPIRED_TEXT_RE.search(text):
        raise GradePageError(page_type='session_expired_notice', body_bytes=body_bytes, session_expired=True)
    if not soup.find('table', class_='displayTag'):
        if _LOGIN_REDIRECT_RE.search(html):
            raise GradePageError(page_type='login_redirect', body_bytes=body_bytes, session_expired=True)
        if _GENERIC_REDIRECT_RE.search(html) and len(text) < 200:
            raise GradePageError(page_type='redirect_page', body_bytes=body_bytes)
    error = soup.find('td', class_='errorTop')
    if error:
        message = error.get_text(strip=True)
        if current and re.search(r'未打开|未开放|未开启|尚未开[通放启]|已关闭|暂[未时]关闭|非.*查询时间', message):
            raise RuntimeError('本学期成绩查询未打开')
        if not _EMPTY_GRADE_RE.search(message):
            raise GradePageError(page_type='error_top', body_bytes=body_bytes)
    return soup


def _grade_read(method):
    """错误绑定到实际发起请求的会话，避免用上层调用前观察到的旧版本。"""
    @wraps(method)
    def read(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except (GradePageError, requests.RequestException) as error:
            if hasattr(self, '_cookie_version'):
                error.cookie_version = self._cookie_version
            raise
    return read


class URP_query:
    def __init__(self, url, account):
        self.url = normalize_urp_url(url)
        self.account = account
        self.x = requests.session()
        allowed_transports = None
        if get_urp_routing().get('transport') == 'auto':
            try:
                from services import urp_routing_store
                allowed_transports = urp_routing_store.get_available_transports(self.url, mode='auto')
            except (OSError, sqlite3.Error):
                allowed_transports = None
        configure_urp_transport(self.x, self.url, allowed_transports=allowed_transports)
        user_cookies, self._cookie_version = load_user_cookies(
            self.account,
            self.url,
            allow_legacy=bool(current_temporary_session(self.account)),
            with_version=True,
        )
        self.x.cookies.update(user_cookies)

    def _request(self, method, url, **kwargs):
        # 限制教务请求的等待时间，保留调用方的更短预算。
        if kwargs.get('timeout') is None:
            kwargs['timeout'] = 10
        kwargs['timeout'] = _request_timeout(kwargs['timeout'])
        origin = _http_origin(self.url)
        started_at = time.time()
        try:
            response = _request_with_origin_guard(self.x.request, origin, url, method, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as error:
            self._report_upstream_failure(getattr(error.request, 'url', None) or url, started_at)
            raise
        if response.status_code in (502, 503, 504):
            self._report_upstream_failure(response.url or url, started_at)
        response.raise_for_status()
        self._check_login_response(response)
        return response

    def _report_upstream_failure(self, url, started_at):
        tracker = getattr(self.x, '_urp_transport_state', None)
        if isinstance(tracker, dict) and tracker.get('mode') == 'blocked':
            return
        origin = _http_origin(self.url)
        if origin and origin == _http_origin(url):
            from services.urp_service import mark_urp_query_route_unavailable
            from services.urp_transport import get_session_transport
            mark_urp_query_route_unavailable(self.url, started_at, transport=get_session_transport(self.x))

    def _check_login_response(self, response):
        if _looks_like_urp_login_page(response):
            from services.urp_service import invalidate_login_cache
            error = URPSessionExpiredError('教务会话已过期，请重试查询。', response=response)
            if hasattr(self, '_cookie_version'):
                error.cookie_version = self._cookie_version
                invalidate_login_cache(self.account, self.url, failed_version=self._cookie_version)
            else:
                invalidate_login_cache(self.account, self.url)
            raise error

    # ==================== 成绩查询 ====================

    def _fetch_score_html(self):
        """获取成绩总览页面 HTML"""
        if not hasattr(self, '_score_html'):
            score_url = f"{self.url}gradeLnAllAction.do?type=ln&oper=qbinfo&"
            response = self._request('GET', score_url, verify=False, timeout=10)
            self._score_html = _response_text(response)
            self._score_html_bytes = _response_body_bytes(response, self._score_html)
        return self._score_html

    def _score_overview(self):
        if not hasattr(self, '_score_overview_soup'):
            html = self._fetch_score_html()
            soup = _parse_grade_page(html, body_bytes=getattr(self, '_score_html_bytes', None))
            _check_grade_markup(soup, html)
            self._semester_tables = _semester_tables(soup)
            self._score_overview_soup = soup
        return self._score_overview_soup

    @_grade_read
    def get_semesters(self):
        """获取所有学期列表（解析页面锚点）"""
        soup = self._score_overview()
        anchors = soup.find_all('a', attrs={'name': True})
        semesters = []
        for a in anchors:
            name = a.get('name', '').strip()
            if name and ('学年' in name or '学期' in name):
                semesters.append(name)
        return semesters

    @_grade_read
    def score_by_semester(self, semester):
        """查询指定学期的及格成绩"""
        self._score_overview()
        score_table = self._semester_tables.get(semester)
        if score_table is None:
            return []

        return _parse_grade_courses(
            self._score_overview_soup,
            table=score_table,
            page_type='missing_semester_table',
            fallback_layout=(8, 2, 4, 7, None),
        )

    @_grade_read
    def score_current_semester(self):
        """查询本学期成绩"""
        response = self._request('GET', f'{self.url}bxqcjcxAction.do', params={
            'mytype': 'bxqcj', 'yzxh': self.account
        }, verify=False, timeout=10)
        html = _response_text(response)
        soup = _parse_grade_page(html, current=True, body_bytes=_response_body_bytes(response, html))
        _check_grade_markup(soup, html)
        return _parse_grade_courses(
            soup,
            page_type='missing_current_table',
            fallback_layout=(8, 2, 4, 7, None),
        )

    @_grade_read
    def score_failed(self):
        """查询不及格成绩，分为尚不及格和曾不及格"""
        response = self._request('GET', f'{self.url}gradeLnAllAction.do', params={
            'type': 'ln', 'oper': 'bjg', 'yzxh': self.account
        }, verify=False)
        html = _response_text(response)
        soup = _parse_grade_page(html, body_bytes=_response_body_bytes(response, html))
        _check_grade_markup(soup, html, failed_records=True)

        def parse_table(table):
            return _parse_grade_courses(
                soup,
                table=table,
                page_type='missing_failed_tables',
                include_exam_time=True,
                fallback_layout=(9, 2, 4, 7, 8),
            )

        tables = soup.find_all('table', class_='displayTag')
        _require_grade_content(soup, tables, page_type='missing_failed_tables')
        return {
            'current': parse_table(tables[0]) if len(tables) > 0 else [],
            'past':    parse_table(tables[1]) if len(tables) > 1 else [],
        }

    def _clean_cell_text(self, cell):
        return cell.get_text(' ', strip=True).replace('\xa0', ' ').strip()

    def _parse_gpa_detail_tables(self, soup):
        """解析绩点页面中的学期绩点明细表。"""
        for table in soup.find_all('table', class_='displayTag'):
            rows = table.find_all('tr')
            if not rows:
                continue

            headers = [self._clean_cell_text(cell) for cell in rows[0].find_all(['th', 'td'])]
            if headers[:4] != ['学年学期', '学分绩点', '学位绩点', '加权学分学位绩点']:
                continue

            details = []
            for row in rows[1:]:
                cols = [self._clean_cell_text(cell) for cell in row.find_all('td')]
                if len(cols) < len(headers):
                    continue
                details.append({headers[index]: cols[index] for index in range(len(headers))})
            return details
        return None

    @_grade_read
    def score_gpa(self):
        """查询学分绩点、学位绩点和学期绩点明细"""
        response = self._request('GET', f'{self.url}gradeLnAllAction.do', params={'oper': 'queryXfjd'}, verify=False)
        html = _response_text(response)
        soup = _parse_grade_page(html, body_bytes=_response_body_bytes(response, html))
        _check_grade_markup(soup, html)
        inputs = soup.find_all('input', style=re.compile(r'(?:^|;)\s*width\s*:\s*60px\s*(?:;|$)', re.I))
        details = self._parse_gpa_detail_tables(soup)
        has_value = any(field.get('value', '').strip() for field in inputs)
        _require_grade_content(soup, has_value or details is not None, page_type='missing_gpa_fields')
        return {
            '学分绩点': inputs[0].get('value') if len(inputs) > 0 else None,
            '学位绩点': inputs[1].get('value') if len(inputs) > 1 else None,
            '加权学分学位绩点': inputs[2].get('value') if len(inputs) > 2 else None,
            '学期绩点明细': details or [],
        }

    @_grade_read
    def get_exam_sessions(self, timeout=10):
        """获取考试成绩查询页面的所有学期及考试名称列表"""
        response = self._request('GET', f'{self.url}cjSearchAction.do', params={
            'oper': 'getKscjList', 'yzxh': self.account
        }, verify=False, timeout=timeout)
        response.raise_for_status()
        html = _response_text(response)
        soup = _parse_grade_page(html, body_bytes=_response_body_bytes(response, html))
        _check_grade_markup(soup, html)
        semesters = []
        select = soup.find('select', {'name': 'jxzxjh'})
        _require_grade_content(soup, select, page_type='missing_exam_select')
        if select:
            for opt in select.find_all('option'):
                val = opt.get('value', '').strip()
                text = opt.get_text(strip=True)
                if val:
                    semesters.append({'value': val, 'text': text})
        exams = []
        for name, ksbh, jxzxjh in re.findall(
            r'new\s+Array\s*\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)', html
        ):
            exams.append({'name': name, 'ksbh': ksbh, 'jxzxjh': jxzxjh})
        if semesters and not exams:
            _require_grade_content(soup, False, page_type='missing_exam_sessions')
        return {'semesters': semesters, 'exams': exams}

    @_grade_read
    def score_resit(self, jxzxjh, ksbh, timeout=10):
        """查询指定考试的成绩"""
        response = self._request('POST', f'{self.url}cjSearchAction.do', params={'oper': 'tjcx'}, data={
            'jxzxjh': jxzxjh, 'ksbh': ksbh, 'yzxh': self.account
        }, verify=False, timeout=timeout)
        response.raise_for_status()
        html = _response_text(response)
        soup = _parse_grade_page(html, body_bytes=_response_body_bytes(response, html))
        _check_grade_markup(soup, html)
        return _parse_grade_courses(
            soup,
            page_type='missing_exam_table',
            fallback_layout=(6, 2, 4, 5, None),
        )
    # ==================== 评教 ====================

    def check_evaluation(self):
        response = self._request(
            'GET', f'{self.url}jxpgXsAction.do',
            params={'oper': 'listWj', 'yzxh': self.account},
            headers={'Referer': f'{self.url}menu/menu.jsp'}, verify=False,
        )
        pg_lists = _response_text(response)

        closed_markers = (
            '\u975e\u6559\u5b66\u8bc4\u4f30\u65f6\u671f',
            '\u8bc4\u4f30\u65f6\u95f4\u5df2\u8fc7',
        )
        text_candidates = [pg_lists]
        for encoding in ('utf-8', 'gbk', 'gb18030'):
            try:
                text_candidates.append(response.content.decode(encoding))
            except UnicodeDecodeError:
                pass
        if any(marker in text for text in text_candidates for marker in closed_markers):
            return []

        soup = BeautifulSoup(pg_lists, 'html.parser')

        pg_list = []
        for tr in soup.find_all('tr'):
            tds = tr.find_all('td')
            if len(tds) >= 4 and tds[3].get_text(strip=True) == '否':
                img_tag = tr.find('img')
                if img_tag and 'name' in img_tag.attrs:
                    parts = img_tag['name'].split('#@')
                    if len(parts) >= 6:
                        pg_list.append({
                            "未评课程": parts[4],
                            "教师": parts[2],
                            "wjbm": parts[0],
                            "bpr": parts[1],
                            "pgnr": parts[5],
                            "oper": "wjShow"
                        })
        return pg_list

    def do_evaluation(self, pg_list):
        url = f'{self.url}jxpgXsAction.do'
        wjpg_url = f'{self.url}jxpgXsAction.do?oper=wjpg'
        headers_show = {
            **_EVAL_HEADERS_BASE,
            'Host': self.url,
            'Content-Length': '235',
            'Origin': self.url,
            'Referer': f'{self.url}jxpgXsAction.do?oper=listWj&yzxh={self.account}',
        }
        headers_submit = {
            **_EVAL_HEADERS_BASE,
            'Host': self.url,
            'Origin': self.url,
            'Referer': url,
        }

        for course in pg_list:
            wjbm, bpr, pgnr = course['wjbm'], course['bpr'], course['pgnr']
            form_response = self._request('POST', url, data={'wjbm': wjbm, 'bpr': bpr, 'pgnr': pgnr, 'oper': 'wjShow'},
                                          headers=headers_show, verify=False)
            wjshow_r = _response_text(form_response)
            if '您没有可回答的问卷' in wjshow_r:
                return False, '您没有可回答的问卷'

            soup = BeautifulSoup(wjshow_r, 'html.parser')

            # 动态解析题目 ID 和选项
            evaluation_data = {
                'wjbm': wjbm,
                'bpr': bpr,
                'pgnr': pgnr,
                'xumanyzg': 'zg',
                'wjbz': '',
                'zgpj': ''
            }

            # 遍历所有 tr，按题目收集选项
            question_options = {}  # {qid: [(name, value, score), ...]}
            for tr in soup.find_all('tr'):
                input_tags = tr.find_all('input')
                qids_in_row = []

                for inp in input_tags:
                    name = inp.get('name', '')
                    inp_type = inp.get('type', 'text')
                    value = inp.get('value', '')

                    if name.isdigit():
                        if name not in qids_in_row:
                            qids_in_row.append(name)
                        if inp_type in ('radio', 'checkbox'):
                            # 从 value 中提取分数，如 '20_1' → 20, '5_0.9' → 5
                            try:
                                score_part = value.split('_')[0]
                                score = float(score_part)
                            except (ValueError, IndexError):
                                score = 0
                            question_options.setdefault(name, []).append((name, value, score))

                # 同一行内的题目，选最高分
                for qid in qids_in_row:
                    if qid in question_options and qid not in evaluation_data:
                        opts = question_options[qid]
                        if opts:
                            best = max(opts, key=lambda x: x[2])
                            evaluation_data[qid] = best[1]

            # 处理未被 tr 行覆盖的题目（textarea、hidden、独立 radio 等）
            for inp in soup.find_all(['input', 'textarea']):
                name = inp.get('name', '')
                if name.isdigit() and name not in evaluation_data:
                    inp_type = inp.get('type', 'text')
                    if inp_type == 'radio' and inp.get('checked'):
                        evaluation_data[name] = inp.get('value', '')
                    elif inp_type not in ('radio', 'checkbox'):
                        evaluation_data[name] = inp.get('value', '')

            r = _response_text(self._request('POST', wjpg_url, data=evaluation_data, headers=headers_submit, verify=False))
            if '评估成功' not in r:
                return False, '评价失败'
        return True, '评价成功'

    # ==================== 课表查询 ====================

    def schedule_cx(self):
        """优先更新按周课表，原入口空白时查询最近一期有课的历年课表。"""
        schedule = self._fetch_current_schedule()
        if not schedule:
            return self._update_schedule_from_history()

        save_json_file(user_data_file(self.account, 'schedule.json'), schedule)
        return schedule

    def _update_schedule_from_history(self):
        from services.urp_service import get_config, read_raw_schedule

        history = self.historical_schedule_cx(include_details=True)
        schedule = history.get('weekly_schedule', {})
        config = get_config()
        cached = read_raw_schedule(self.account, config)
        semester = history['semester']
        different_semester = self._historical_semester_differs(semester, config.get('semester_start'))
        courses = [course for week in schedule.values() for course in week]
        # 缺少标识字段的明细可能使现有调课无法匹配原课程。
        has_identity = all(course['课程号'] and course['教师'] for course in courses)
        if schedule and not different_semester and (has_identity or not any(cached.values())):
            save_json_file(user_data_file(self.account, 'schedule.json'), schedule)
            return schedule

        grid = history['courses']
        if not grid and schedule:
            grid = list({tuple(course.items()): course for course in courses}.values())
        if not grid:
            raise ValueError('未查到可用的课程表，请稍后重试')
        label = next((entry['label'] for entry in history['semesters'] if entry['value'] == semester), semester)
        reference = {'semester': semester, 'label': label, 'courses': grid}
        if different_semester:
            reference['reason'] = 'different_semester'
        save_json_file(user_data_file(self.account, 'schedule_reference.json'), reference)
        return cached

    @staticmethod
    def _historical_semester_differs(semester, semester_start):
        match = re.fullmatch(r'(\d{4})-(\d{4})-([12])-1', semester)
        if not match:
            return False
        try:
            start = date.fromisoformat(semester_start or '')
        except (ValueError, TypeError):
            return False
        year = int(match.group(int(match[3])))
        return start.year != year or (start.month >= 7) != (match[3] == '1')

    def _fetch_current_schedule(self):
        headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6',
            'Connection': 'keep-alive',
            'Referer': f'{self.url}menu/menu.jsp',
            'Upgrade-Insecure-Requests': '1',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36 Edg/145.0.0.0',
        }
        response = self._request(
            'GET',
            f'{self.url}xkAction.do',
            headers=headers,
            params={'actionType': '6', 'yzxh': self.account},
            verify=False,
        )
        return self._parse_weekly_schedule(BeautifulSoup(_response_text(response), 'html.parser'))

    def _parse_weekly_schedule(self, soup):
        def expand_header_cells(header_row):
            names = []
            for cell in header_row.find_all(['th', 'td'], recursive=False):
                label = _normalize_table_header(cell.get_text(' ', strip=True))
                span = _parse_cell_span(cell, 'colspan')
                names.extend([label] + [''] * (span - 1))
            return names

        def is_schedule_header(names):
            header_set = set(names)
            return all(header_set.intersection(group) for group in (
                _COURSE_NAME_HEADERS,
                ('周次', '上课周次'),
                ('星期', '上课星期'),
                ('节次', '上课节次'),
            ))

        course_table = None
        matched_header_row = None
        header_names = []
        for header_row in soup.select('thead tr'):
            candidate_names = expand_header_cells(header_row)
            if is_schedule_header(candidate_names):
                course_table = header_row.find_parent('table')
                matched_header_row = header_row
                header_names = candidate_names
                break
        if course_table is None:
            for header_row in soup.find_all('tr'):
                if not header_row.find('th', recursive=False):
                    continue
                candidate_names = expand_header_cells(header_row)
                if is_schedule_header(candidate_names):
                    course_table = header_row.find_parent('table')
                    matched_header_row = header_row
                    header_names = candidate_names
                    break
        if course_table is None:
            return {}

        header_indexes = {}
        for index, name in enumerate(header_names):
            if name:
                header_indexes.setdefault(name, index)

        def header_index(*names):
            for name in names:
                index = header_indexes.get(_normalize_table_header(name))
                if index is not None:
                    return index
            return None

        def cell_text(cell_map, *names):
            index = header_index(*names)
            cell = cell_map.get(index) if index is not None else None
            if cell is None:
                return ''
            return _clean_table_text(cell)

        num_cols = len(header_names)
        week_col_idx = header_index('周次', '上课周次')
        course_name_col_idx = header_index(*_COURSE_NAME_HEADERS)

        schedule_by_week = defaultdict(list)
        # col_idx -> [remaining_rows, cell]
        active_spans = {}
        last_course_info = {}

        for row in course_table.find_all('tr'):
            if row.find_parent('table') is not course_table:
                continue
            if row.find_parent('thead') is not None or row is matched_header_row:
                continue

            tds = row.find_all('td', recursive=False)
            if not tds:
                if row.find('th', recursive=False):
                    active_spans.clear()
                continue

            if len(tds) == 1 and _parse_cell_span(tds[0], 'colspan') > 1:
                for col_idx in list(active_spans):
                    active_spans[col_idx][0] -= 1
                    if active_spans[col_idx][0] <= 0:
                        del active_spans[col_idx]
                continue

            total_row_colspan = sum(_parse_cell_span(td, 'colspan') for td in tds)
            if total_row_colspan >= num_cols:
                active_spans.clear()

            had_active_spans = bool(active_spans)
            row_cells = {}
            own_cols = set()

            if had_active_spans or total_row_colspan >= num_cols:
                col_idx = 0
                cell_iter = iter(tds)
                while col_idx < num_cols:
                    span_entry = active_spans.get(col_idx)
                    if span_entry is not None:
                        row_cells[col_idx] = span_entry[1]
                        span_entry[0] -= 1
                        if span_entry[0] <= 0:
                            del active_spans[col_idx]
                        col_idx += 1
                        continue
                    cell = next(cell_iter, None)
                    if cell is None:
                        break
                    colspan = _parse_cell_span(cell, 'colspan')
                    rowspan = _parse_cell_span(cell, 'rowspan')
                    row_cells[col_idx] = cell
                    own_cols.add(col_idx)
                    if rowspan > 1:
                        for c in range(col_idx, min(num_cols, col_idx + colspan)):
                            active_spans[c] = [rowspan - 1, cell]
                    col_idx += colspan
            else:
                if len(tds) < 7 or not last_course_info.get('课程名'):
                    continue
                if week_col_idx is not None and week_col_idx > 0 and week_col_idx + len(tds) <= num_cols:
                    offset = week_col_idx
                else:
                    offset = num_cols - len(tds)
                for idx, cell in enumerate(tds):
                    row_cells[offset + idx] = cell
                    own_cols.add(offset + idx)

            raw_course_name = cell_text(row_cells, *_COURSE_NAME_HEADERS)
            raw_week = cell_text(row_cells, '周次', '上课周次')
            if (
                course_name_col_idx in own_cols
                and _normalize_table_header(raw_course_name) in set(_COURSE_NAME_HEADERS)
                and _normalize_table_header(raw_week) in {'周次', '上课周次'}
            ):
                active_spans.clear()
                continue

            if had_active_spans or total_row_colspan >= num_cols:
                course_no = cell_text(row_cells, *_COURSE_NO_HEADERS)
                course_seq = cell_text(row_cells, *_COURSE_SEQ_HEADERS)
                current_course_info = {
                    '课程号': course_no,
                    'course_no': course_no,
                    'course_seq': course_seq,
                    '课程名': raw_course_name,
                    '学分': cell_text(row_cells, '学分'),
                    '课程属性': cell_text(row_cells, '课程属性'),
                    '考试类型': cell_text(row_cells, '考试类型'),
                    '教师': cell_text(row_cells, '教师', '任课教师').rstrip('* '),
                    '修读方式': cell_text(row_cells, '修读方式'),
                    '选课状态': cell_text(row_cells, '选课状态'),
                }
                last_course_info = current_course_info
            else:
                current_course_info = last_course_info

            if not current_course_info.get('课程名'):
                continue

            week_str = raw_week
            if not week_str:
                continue

            day_str = cell_text(row_cells, '星期', '上课星期')
            period_str = cell_text(row_cells, '节次', '上课节次')
            duration_str = cell_text(row_cells, '节数', '上课节数')
            campus_str = cell_text(row_cells, '校区')
            building_str = cell_text(row_cells, '教学楼')
            room_str = cell_text(row_cells, '教室')

            weeks = self._parse_weeks(week_str)
            period_num = self._parse_period(period_str)
            location = f'{campus_str}{building_str}{room_str}'
            for week in weeks:
                schedule_by_week[week].append({
                    **current_course_info,
                    '星期': day_str,
                    '节次': period_num,
                    '节数': duration_str,
                    '校区': campus_str,
                    '教学楼': building_str,
                    '教室': room_str,
                    '位置': location,
                })

        return {str(week): courses for week, courses in schedule_by_week.items()}

    def historical_schedule_cx(self, semester=None, *, include_details=False):
        """查询指定学期；默认从新到旧选择第一期有课的课表。"""
        requested = (semester or '').strip()
        if requested:
            return self._fetch_historical_schedule(requested, include_details=include_details)

        initial = self._fetch_historical_schedule('', include_details=include_details)
        semesters = initial['semesters']
        newest = None
        for value in self._historical_semesters_newest_first(semesters):
            if initial['semester'] == value and (initial['courses'] or initial.get('weekly_schedule')):
                return initial
            result = self._fetch_historical_schedule(value, include_details=include_details, allow_empty=True)
            result['semesters'] = semesters
            if result['courses'] or result.get('weekly_schedule'):
                return result
            if newest is None:
                newest = result
        return newest or initial

    def _fetch_historical_schedule(self, semester, *, include_details=False, allow_empty=False):
        """请求并解析一个指定学期的历年课表页面。"""
        base_url = self.url.rstrip('/')
        schedule_url = f'{base_url}/lnkbcxAction.do'
        parsed_url = urlsplit(base_url)
        semester = (semester or '').strip()
        headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6',
            'Cache-Control': 'max-age=0',
            'Connection': 'keep-alive',
            'Content-Type': 'application/x-www-form-urlencoded',
            'Origin': f'{parsed_url.scheme}://{parsed_url.netloc}',
            'Referer': schedule_url,
            'Sec-Fetch-Dest': 'frame',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'same-origin',
            'Sec-Fetch-User': '?1',
            'Upgrade-Insecure-Requests': '1',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36 Edg/152.0.0.0',
            'sec-ch-ua': '"Chromium";v="152", "Not?A_Brand";v="24", "Microsoft Edge";v="152"',
            'sec-ch-ua-mobile': '?0',
            'sec-ch-ua-platform': '"Windows"',
        }
        response = self._request(
            'POST',
            schedule_url,
            headers=headers,
            data={'zxjxjhh': semester},
            verify=False,
        )
        soup = BeautifulSoup(_response_text(response), 'html.parser')

        semesters = []
        selected_semester = ''
        for option in soup.select('select[name="zxjxjhh"] option'):
            value = option.get('value', '').strip()
            label = option.get_text(' ', strip=True)
            if value:
                semesters.append({'value': value, 'label': label})
                if option.has_attr('selected'):
                    selected_semester = value

        grid_table = self._find_historical_grid(soup)
        if not grid_table and not (allow_empty or include_details) and (semester or not semesters):
            raise Exception("未找到历年课表网格，学校可能暂未开放课表查询")

        result = {
            'semester': semester or selected_semester,
            'semesters': semesters,
            'courses': self._parse_historical_grid(grid_table) if grid_table else [],
        }
        if include_details:
            try:
                weekly = self._parse_weekly_schedule(soup)
            except ValueError:
                # 周次无法解析时保留原始网格作为参考。
                weekly = {}
            has_valid_slots = all(
                course['星期'] in {'1', '2', '3', '4', '5', '6', '7'}
                and course['节次'].isdecimal() and int(course['节次']) > 0
                and course['节数'].isdecimal() and int(course['节数']) > 0
                for courses in weekly.values() for course in courses
            )
            result['weekly_schedule'] = weekly if has_valid_slots else {}
        return result

    @staticmethod
    def _historical_semesters_newest_first(semesters):
        """按学年和学期排序；无法识别日期的选项放在最后。"""
        candidates = []
        for index, option in enumerate(semesters or []):
            if not isinstance(option, dict):
                continue

            value = str(option.get('value') or '').strip()
            label = str(option.get('label') or '').strip()
            if not value:
                continue

            years = re.findall(
                r'(?<!\d)(?:19|20)\d{2}(?!\d)', value
            )
            if len(years) < 2:
                years = re.findall(
                    r'(?<!\d)(?:19|20)\d{2}(?!\d)', label
                )
            term = 0
            term_match = re.search(r'-(1|2)(?:-|$)', value)
            if term_match:
                term = int(term_match.group(1))
            elif '下' in label or '春' in label:
                term = 2
            elif '上' in label or '秋' in label:
                term = 1
            year = int(years[1]) if len(years) >= 2 and term else 0
            candidates.append((year, term if year else 0, -index, value))

        return list(dict.fromkeys(value for _, _, _, value in sorted(candidates, reverse=True)))

    @staticmethod
    def _find_historical_grid(soup):
        """定位 ``#dayin`` 中的星期网格，避免误选课程明细表。"""
        dayin = soup.find(id='dayin')
        tables = []
        if dayin:
            tables.extend(dayin.find_all('table', class_='displayTag'))
        # 部分学校页面可能没有保留 dayin 容器，保留兼容性回退；
        # 有 dayin 时不扫描容器外的表格，避免同页课程明细表被误选。
        if not tables and not dayin:
            tables = soup.find_all('table', class_='displayTag')

        for table in tables:
            thead = table.find('thead')
            if not thead:
                continue
            day_headers = thead.find_all('td', class_='sortable')
            if len(day_headers) == 9 and not thead.find('th', class_='sortable'):
                return table
        return None

    @classmethod
    def _parse_historical_grid(cls, grid_table):
        period_pattern = re.compile(r'第+\s*([一二三四五六七八九十\d]{1,3})\s*节+')
        courses = []

        for row in grid_table.find_all('tr'):
            cells = row.find_all(['td', 'th'], recursive=False)
            if not cells:
                continue

            period_index = None
            period = None
            for index, cell in enumerate(cells):
                match = period_pattern.search(cell.get_text(' ', strip=True))
                if match:
                    period_index = index
                    period = cls._parse_historical_period(match.group(1))
                    break
            if period_index is None or period is None:
                continue

            day_cells = cells[period_index + 1:period_index + 8]
            if len(day_cells) != 7:
                continue

            for day, cell in enumerate(day_cells, start=1):
                for text in cls._historical_cell_parts(cell):
                    course = cls._parse_historical_course_text(text)
                    if course:
                        course.update({
                            '星期': str(day),
                            '节次': str(period),
                        })
                        courses.append(course)

        courses.sort(key=lambda course: (
            int(course['星期']),
            int(course['节次']),
            course['课程名'],
            course.get('位置', ''),
        ))
        merged = []
        for course in courses:
            if merged:
                previous = merged[-1]
                previous_end = int(previous['节次']) + int(previous['节数'])
                if (
                    previous['星期'] == course['星期']
                    and previous['课程名'] == course['课程名']
                    and previous.get('课序', '') == course.get('课序', '')
                    and previous.get('位置', '') == course.get('位置', '')
                    and previous_end == int(course['节次'])
                ):
                    previous['节数'] = str(int(previous['节数']) + int(course['节数']))
                    continue
            merged.append(course)
        return merged

    @staticmethod
    def _parse_historical_period(token):
        if token.isdigit():
            return int(token)
        number_map = {
            '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
            '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
        }
        if token in number_map:
            return number_map[token]
        if len(token) == 2 and token[0] == '十' and token[1] in number_map:
            return 10 + number_map[token[1]]
        return None

    @staticmethod
    def _historical_cell_parts(cell):
        text = cell.get_text('\n', strip=True)
        parts = []
        for part in re.split(r'[\r\n]+', text):
            normalized = re.sub(r'\s+', ' ', part.replace('\xa0', ' ')).strip()
            if normalized:
                parts.append(normalized)
        return parts

    @staticmethod
    def _parse_historical_course_text(text):
        match = re.match(r'^(.*?)(?:_(\d+))?\s*\(([^()]*)\)\s*$', text)
        if match:
            course_name = match.group(1).strip()
            class_no = match.group(2) or ''
            location = match.group(3).strip()
        else:
            course_name = text.strip()
            class_no = ''
            location = ''
        if not course_name or re.sub(r'\s+', '', course_name).rstrip('。') in {
            '暂无课程', '暂无数据', '暂无课表', '没有课程', '无课程', '无数据', '无', '--',
        }:
            return None

        campus = ''
        campus_match = re.search(r'(.+?校区)', location)
        if campus_match:
            campus = campus_match.group(1)

        return {
            '课程号': '',
            '课程名': course_name,
            '学分': '',
            '教师': '',
            '节数': '1',
            '校区': campus,
            '教学楼': '',
            '教室': '',
            '位置': location,
            '课序': class_no,
        }

    @staticmethod
    def _parse_weeks(week_str):
        """解析周次字符串，如 '第1-16周' '1,5-13周' → [1, 5, 6, ..., 13]"""
        week_str = week_str.replace('周', '').replace('第', '').strip()
        if not week_str:
            return []
        weeks = []
        for part in week_str.split(','):
            part = part.strip()
            if '-' in part:
                start, end = part.split('-')
                weeks.extend(range(int(start), int(end) + 1))
            elif part:
                weeks.append(int(part))
        return sorted(set(weeks))

    @staticmethod
    def _parse_period(period_str):
        """解析节次字符串，如 '第一节' -> '1'"""
        period_map = {
            '第一节': '1', '第二节': '2', '第三节': '3', '第四节': '4',
            '第五节': '5', '第六节': '6', '第七节': '7', '第八节': '8',
            '第九节': '9', '第十节': '10'
        }
        return period_map.get(period_str, period_str)

    # ==================== 考试查询 ====================

    @staticmethod
    def _has_exam_access_error(soup):
        # Keep inline fragments together, without joining unrelated help, menu
        # or course text into a single synthetic error message.
        blocks = defaultdict(list)
        for text in soup.strings:
            if not text.strip():
                continue
            block = text.find_parent(['p', 'div', 'li', 'td', 'th', 'section', 'body'])
            blocks[id(block) if block is not None else id(soup)].append(text)

        for parts in blocks.values():
            message = re.sub(r'\s+', '', ''.join(parts))
            for sentence in re.split(r'[。！!；;]', message):
                if re.match(r'^(?:(?:温馨提示|提示|帮助|说明|系统提示)[：:,，]?)?(?:如|若|当您|遇到)', sentence):
                    continue
                if re.search(r'(?:没有|暂无|无|未获得|缺少)(?:(?:此|该|本)功能的?)?(?:访问|查询|查看|操作|使用)?权限'
                             r'|权限不足|无权(?:查看|访问|查询)|(?:没有|尚未|未)登录|请(?:先|重新)登录|登录(?:已)?(?:失效|过期)',
                             sentence):
                    return True
        return False

    @staticmethod
    def _is_empty_exam_placeholder(cells):
        non_empty = [c for c in cells if c]
        if not non_empty:
            return True
        if len(non_empty) == 1:
            text = non_empty[0]
            if re.fullmatch(
                r'(?:暂无|未安排|(?:暂无|没有|未找到|未安排|未查询到|查无|无)(?:任何|相关)?(?:考试安排信息|考试安排|考试信息|考试|安排|数据|记录)'
                r'|共\s*0\s*条(?:记录)?|No items found|[-—–/]+)[。.!！]?',
                text,
                re.I,
            ):
                return True
        return False

    def exam_cx(self, *, started_ns=None):
        from services.urp_service import ExamUpdateSuperseded, persist_exams_cache
        started_ns = started_ns or time.time_ns()

        headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6',
            'Connection': 'keep-alive',
            'Referer': f'{self.url}menu/menu.jsp',
            'Upgrade-Insecure-Requests': '1',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 Edg/144.0.0.0',
        }
        response = self._request('GET', f'{self.url}ksApCxAction.do',
                               params={'oper': 'getKsapXx', 'yzxh': self.account},
                               headers=headers, verify=False)
        response.raise_for_status()
        html = _response_text(response)
        markup = re.sub(r'<!--.*?-->|<script\b[^>]*>.*?</script\s*>', '', html, flags=re.I | re.S)
        if len(re.findall(r'<table\b', markup, re.I)) > len(re.findall(r'</table\s*>', markup, re.I)):
            raise ValueError('考试安排页面不完整，请稍后重试')

        soup = BeautifulSoup(html, 'html.parser')

        # Ignore hidden errors in both the message and placeholder checks,
        # without stripping legitimate data from responsive table columns.
        for node in reversed(soup.find_all(True)):
            if node.name in ('head', 'script', 'style', 'template', 'noscript'):
                node.clear()
                continue
            hidden = (node.has_attr('hidden') or node.get('aria-hidden', '').lower() == 'true'
                      or {'hidden', 'd-none', 'hide'}.intersection(node.get('class', ()))
                      or re.search(r'(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b',
                                   node.get('style', ''), re.I))
            if hidden and self._has_exam_access_error(node):
                node.clear()
        if self._has_exam_access_error(soup):
            raise ValueError('考试安排访问受限或登录已失效，请重新登录后重试')

        exam_table = next(
            (t for t in soup.find_all('table')
             if any('考试名' in th.get_text() and th.find_parent('table') is t
                    for th in t.find_all('th'))),
            None
        )
        if not exam_table:
            raise Exception("未找到考试安排表格，学校可能暂未开放考试查询")

        # 若表头可识别则按列名映射，同时兼容 9 列（无准考证号/备注）及 10+ 列标准格式。
        header_indexes = {}
        for row in exam_table.find_all('tr'):
            if row.find_parent('table') is not exam_table:
                continue
            ths = row.find_all('th', recursive=False)
            if not ths:
                continue
            labels = []
            for cell in ths:
                label = _normalize_table_header(cell.get_text(' ', strip=True))
                span = _parse_cell_span(cell, 'colspan')
                labels.extend([label] + [''] * (span - 1))
            if any('考试名' in label for label in labels):
                for idx, label in enumerate(labels):
                    if label:
                        header_indexes.setdefault(label, idx)
                break

        def col_index(default_idx, *names):
            for name in names:
                idx = header_indexes.get(_normalize_table_header(name))
                if idx is not None:
                    return idx
            return default_idx

        idx_map = {
            '考试名': col_index(0, '考试名', '考试名称'),
            '校区': col_index(1, '校区'),
            '教学楼': col_index(2, '教学楼'),
            '教室': col_index(3, '教室', '考场'),
            '课程': col_index(4, '课程', '课程名', '课程名称'),
            '考试周次': col_index(5, '考试周次', '周次'),
            '考试星期': col_index(6, '考试星期', '星期'),
            '考试时间': col_index(7, '考试时间', '时间'),
            '座位号': col_index(8, '座位号', '座位'),
        }
        required_cols = max(idx_map.values()) + 1

        exams_by_week = {}
        # 行样式不决定是否为考试；只读取该表自己的行和直接单元格。
        for row in exam_table.find_all('tr'):
            if row.find_parent('table') is not exam_table:
                continue
            if row.find_parent('thead') is not None:
                continue
            cols = row.find_all('td', recursive=False)
            if not cols:
                labels = [_clean_table_text(cell) for cell in row.find_all('th', recursive=False)]
                if not self._is_empty_exam_placeholder(labels) and not any('考试名' in label for label in labels):
                    raise ValueError('考试安排表格包含无法识别的提示，请稍后重试')
                continue
            texts = [_clean_table_text(cell).replace('&nbsp;', '').strip() for cell in cols]
            if self._is_empty_exam_placeholder(texts):
                continue
            if len(cols) < required_cols or (sum(bool(text) for text in texts) == 1 and not texts[idx_map['课程']]):
                raise ValueError('考试安排数据解析失败，请稍后重试')
            # 跳过正文内重复的表头行
            if texts[idx_map['考试名']] in ('考试名', '考试名称') and texts[idx_map['课程']] in ('课程', '课程名', '课程名称'):
                continue
            exam = {
                field: texts[index]
                for field, index in idx_map.items()
            }
            exam['位置'] = f"{exam['校区']}{exam['教学楼']}{exam['教室']}"
            week = exam['考试周次']
            exams_by_week.setdefault(week, []).append(exam)

        if not persist_exams_cache(self.account, exams_by_week, started_ns=started_ns):
            raise ExamUpdateSuperseded('已有更新的考试安排，请刷新查看')
        return exams_by_week

    # ==================== 网上选课（不含退课） ====================

    def course_selection_overview(self, *, fajhh='', xdlxdm='', tab_href='', page=None):
        from urp.course_selection import fetch_course_selection_overview
        return fetch_course_selection_overview(
            self,
            fajhh=fajhh,
            xdlxdm=xdlxdm,
            tab_href=tab_href,
            page=page,
        )

    def course_selection_filter(self, *, fajhh='', xdlxdm='', tab_href='', form_values=None, page=None):
        from urp.course_selection import filter_course_selection
        return filter_course_selection(
            self,
            fajhh=fajhh,
            xdlxdm=xdlxdm,
            tab_href=tab_href,
            form_values=form_values,
            page=page,
        )

    def course_selection_submit(
        self,
        kc_ids,
        *,
        fajhh='',
        xdlxdm='',
        tab_href='',
        pre_action_type='',
        submit_action_type='',
    ):
        from urp.course_selection import submit_course_selection
        return submit_course_selection(
            self,
            kc_ids,
            fajhh=fajhh,
            xdlxdm=xdlxdm,
            tab_href=tab_href,
            pre_action_type=pre_action_type,
            submit_action_type=submit_action_type,
        )

    def course_selection_selected(self):
        from urp.course_selection import fetch_selected_courses
        return fetch_selected_courses(self)

    def course_selection_drop(self, *, drop_href='', course_id=''):
        from urp.course_selection import drop_selected_course
        return drop_selected_course(self, drop_href=drop_href, course_id=course_id)
