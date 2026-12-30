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
from urllib.parse import parse_qs, urlsplit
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
from services.config_service import get_urp_routing, normalize_urp_url
from services.urp_transport import configure_urp_transport
from urp.session_store import load_user_cookies
from services.grade_reads import read_grade_page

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


def _evaluation_notices(soup):
    """学校的错误提示可能位于正文，也可能仅通过脚本弹窗给出。"""
    yield (soup.body or soup).get_text(' ', strip=True)
    for script in soup.find_all('script'):
        for match in re.finditer(r"""(?:^|;)\s*(?:window\.)?alert\s*\(\s*(['"])(.*?)\1\s*\)""",
                                 script.string or ''):
            yield match[2]


def _evaluation_answers(html, identity):
    """只接受当前问卷中可识别的评分项。数字隐藏字段、说明文字不能单独证明有问卷。"""
    # HTML 解析器会自动补齐截断的表格或表单，不能发送这类不完整的问卷。
    markup = re.sub(r'<!--.*?-->|<script\b[^>]*>.*?</script\s*>', '', html, flags=re.I | re.S)
    for tag in ('table', 'form'):
        if len(re.findall(fr'<{tag}\b', markup, re.I)) > len(re.findall(fr'</{tag}\s*>', markup, re.I)):
            return None
    soup = BeautifulSoup(html, 'html.parser')
    notices = re.sub(r'\s+', '', ''.join(_evaluation_notices(soup)))
    if re.search(r'维护中|(?:系统|正在)维护|请勿提交|问卷已失效|非教学评估时期|评估时间已过|没有可回答的问卷', notices):
        return None
    controls = soup.find_all(['input', 'textarea'], attrs={'name': True})
    fields, choices = {}, {}
    questionnaire = None
    for control in controls:
        if control.has_attr('disabled'):
            continue
        name, value = control['name'], control.get('value', '')
        if name in identity and value and value != identity[name]:
            return None
        if not name.isdigit():
            continue
        kind = control.get('type', 'text').lower()
        if kind not in ('radio', 'checkbox'):
            fields[name] = value
            continue
        form = control.find_parent('form')
        if choices and form is not questionnaire:
            return None
        if form and not choices:
            questionnaire = form
            action = urlsplit(form.get('action', ''))
            if action.path and action.path.rsplit('/', 1)[-1] != 'jxpgXsAction.do':
                return None
            params = parse_qs(action.query, keep_blank_values=True)
            if any(params.get(key, [value]) != [value] for key, value in {**identity, 'oper': 'wjpg'}.items()):
                return None
        if not form and not control.find_parent('table'):
            return None
        # 学校用 20_1、5_0.9 等值编码选项。某一题的选项可能跨多个表格行。
        score = value.split('_', 1)[0]
        if not re.fullmatch(r'\d+(?:\.\d+)?', score):
            return None
        choices.setdefault(name, []).append((float(score), value))
    if not choices:
        return None
    for name, options in choices.items():
        fields[name] = max(options, key=lambda pair: pair[0])[1]
    return fields


def _evaluation_confirmed(html):
    """仅采信明确的评估回执，忽略脚本常量、注释、否定或相互矛盾的提示。"""
    soup = BeautifulSoup(html, 'html.parser')
    messages = list(_evaluation_notices(soup))
    compact = re.sub(r'\s+', '', ' '.join(messages))
    if re.search(r'失败|异常|错误|维护|非教学评估时期|评估时间已过|(?:未能?|没有|并非|不|无法)(?:成功)?(?:保存|提交|(?:教学)?评估)', compact):
        return False
    return any(re.fullmatch(r'\s*(?:教学)?评估成功\s*[。！!]*\s*', msg) for msg in messages)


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


class _TableClosures(HTMLParser):
    """跟踪原文中的真实表格闭合，忽略注释及脚本中的标签。"""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.closed = 0
        self.selects = 0

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.stack.append('displayTag' in (dict(attrs).get('class') or '').split())
        elif tag == 'select':
            self.selects += 1

    def handle_endtag(self, tag):
        if tag == 'select' and self.selects:
            self.selects -= 1
        if tag == 'table' and self.stack and self.stack.pop():
            self.closed += 1


_INCOMPLETE_SCHEDULE = '教务系统返回的课表不完整，请稍后重试。'


def _check_schedule_markup(html):
    # BeautifulSoup 会自动补齐截断的表格，需在解析前检查原始响应。
    tables = _TableClosures()
    tables.feed(html)
    tables.close()
    if tables.stack or tables.selects:
        raise ValueError(_INCOMPLETE_SCHEDULE)


def _check_grade_markup(soup, html, *, failed_records=False):
    # BeautifulSoup 会自动补全被截断的标签，须检查原始响应中的必需结束标签。
    markup = re.sub(r'<!--.*?-->|<script\b[^>]*>.*?</script\s*>', '', html, flags=re.I | re.S)
    for tag in ('table', 'select', 'script'):
        if len(re.findall(fr'<{tag}\b', markup, re.I)) > len(re.findall(fr'</{tag}\s*>', markup, re.I)):
            if tag == 'table' and failed_records:
                # 学校的不及格记录页缺少外层布局表的结束标签。必须同时拿到
                # 尚未通过和曾未通过两张完整数据表，随后仍逐表验证表头和课程行。
                tables = _TableClosures()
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
        temporary = current_temporary_session(account)
        self._session_id = temporary and temporary['session_id']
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

    def _grade_page(self, method, url, **options):
        def fetch():
            response = self._request(method, url, **options)
            html = _response_text(response)
            return html, _response_body_bytes(response, html)

        return read_grade_page(self, method, url, options, fetch)

    def _fetch_score_html(self):
        """获取成绩总览页面 HTML"""
        if not hasattr(self, '_score_html'):
            score_url = f"{self.url}gradeLnAllAction.do?type=ln&oper=qbinfo&"
            html, body_bytes = self._grade_page('GET', score_url, verify=False, timeout=10)
            self._score_html = html
            self._score_html_bytes = body_bytes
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
        html, body_bytes = self._grade_page('GET', f'{self.url}bxqcjcxAction.do', params={
            'mytype': 'bxqcj', 'yzxh': self.account
        }, verify=False, timeout=10)
        soup = _parse_grade_page(html, current=True, body_bytes=body_bytes)
        _check_grade_markup(soup, html)
        return _parse_grade_courses(
            soup,
            page_type='missing_current_table',
            fallback_layout=(8, 2, 4, 7, None),
        )

    @_grade_read
    def score_failed(self):
        """查询不及格成绩，分为尚不及格和曾不及格"""
        html, body_bytes = self._grade_page('GET', f'{self.url}gradeLnAllAction.do', params={
            'type': 'ln', 'oper': 'bjg', 'yzxh': self.account
        }, verify=False)
        soup = _parse_grade_page(html, body_bytes=body_bytes)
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
        html, body_bytes = self._grade_page('GET', f'{self.url}gradeLnAllAction.do', params={'oper': 'queryXfjd'}, verify=False)
        soup = _parse_grade_page(html, body_bytes=body_bytes)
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
        html, body_bytes = self._grade_page('GET', f'{self.url}cjSearchAction.do', params={
            'oper': 'getKscjList', 'yzxh': self.account
        }, verify=False, timeout=timeout)
        soup = _parse_grade_page(html, body_bytes=body_bytes)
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
        html, body_bytes = self._grade_page('POST', f'{self.url}cjSearchAction.do', params={'oper': 'tjcx'}, data={
            'jxzxjh': jxzxjh, 'ksbh': ksbh, 'yzxh': self.account
        }, verify=False, timeout=timeout)
        soup = _parse_grade_page(html, body_bytes=body_bytes)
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
        closed_markers = ('非教学评估时期', '评估时间已过')
        text_candidates = [pg_lists]
        for encoding in ('utf-8', 'gbk', 'gb18030'):
            try:
                text_candidates.append(getattr(response, 'content', b'').decode(encoding))
            except UnicodeDecodeError:
                pass
        if any(marker in text for text in text_candidates for marker in closed_markers):
            return []

        soup = BeautifulSoup(pg_lists, 'html.parser')
        pg_list = []
        recognized = False
        for tr in soup.find_all('tr'):
            tds = tr.find_all('td', recursive=False)
            if len(tds) < 4:
                continue
            status = tds[3].get_text(strip=True)
            if status == '是':
                recognized = True
            if status != '否':
                continue
            img_tag = tr.find('img', attrs={'name': re.compile('#@')})
            parts = img_tag['name'].split('#@') if img_tag else []
            if len(parts) < 6 or not all(parts[i].strip() for i in (0, 1, 5)):
                raise ValueError('教务系统返回的待评问卷信息不完整。')
            pg_list.append({
                '未评课程': parts[4],
                '教师': parts[2],
                'wjbm': parts[0],
                'bpr': parts[1],
                'pgnr': parts[5],
                'oper': 'wjShow',
            })
        if not pg_list and not recognized:
            text = soup.get_text(strip=True)
            if not re.search(r'没有待评课程|暂无待评课程|没有可评课程|无待评课程|没有可回答的问卷|已全部评(?:估|价)|共0条', text):
                raise ValueError('无法识别待评列表。')
        return pg_list

    def do_evaluation(self, pg_list, *, before_submit=None):
        url = f'{self.url}jxpgXsAction.do'
        headers = {**_EVAL_HEADERS_BASE, 'Origin': _http_origin(self.url)}
        headers_show = {**headers, 'Referer': f'{url}?oper=listWj&yzxh={self.account}'}
        headers_submit = {**headers, 'Referer': url}

        for course in pg_list:
            identity = {key: course[key] for key in ('wjbm', 'bpr', 'pgnr')}
            form_response = self._request('POST', url, data={**identity, 'oper': 'wjShow'},
                                          headers=headers_show, verify=False)
            form_html = _response_text(form_response)
            if '您没有可回答的问卷' in form_html:
                return False, '您没有可回答的问卷，请重新查询待评课程。'
            answers = _evaluation_answers(form_html, identity)
            if not answers:
                return False, '无法核对问卷内容，本项未提交。请重新查询待评课程。'

            # 写入后遇到登录页、断连或跳转均不能重放。307/308 会自动再次发送 POST。
            data = {**identity, 'xumanyzg': 'zg', 'wjbz': '', 'zgpj': '', **answers}
            if before_submit is not None:
                try:
                    before_submit()
                except ValueError as error:
                    return False, str(error)
            try:
                response = self._request('POST', f'{url}?oper=wjpg', data=data,
                                         headers=headers_submit, verify=False, allow_redirects=False)
                confirmed = 200 <= getattr(response, 'status_code', 200) < 300 and _evaluation_confirmed(
                    _response_text(response))
            except requests.RequestException:
                confirmed = False
            if not confirmed:
                return False, '无法确认本门课程是否提交成功，请重新查询待评课程。'
        return True, '评价成功'

    # ==================== 课表查询 ====================

    def schedule_cx(self):
        """优先更新按周课表，原入口空白时查询最近一期有课的历年课表。"""
        from services.schedule_cache_service import begin_schedule_update

        update = begin_schedule_update(self.account, self._session_id, user_data_file(self.account, 'schedule.json'))
        schedule = self._fetch_current_schedule()
        if not schedule:
            return self._update_schedule_from_history(update)

        update.publish(self.account, schedule)
        return schedule

    def _update_schedule_from_history(self, update):
        from services.urp_service import read_raw_schedule

        history = self.historical_schedule_cx(include_details=True)
        schedule = history.get('weekly_schedule', {})
        config = update.semester
        cached = read_raw_schedule(self.account, config)
        semester = history['semester']
        reference_reason = self._historical_reference_reason(semester, config.get('semester_start'))
        courses = [course for week in schedule.values() for course in week]
        # 缺少标识字段的明细仅用于兜底，避免覆盖已有的完整课表。
        has_identity = all(course['课程号'] and course['教师'] for course in courses)
        if schedule and not reference_reason and (has_identity or not any(cached.values())):
            update.publish(self.account, schedule, only_if_empty=not has_identity)
            return schedule

        grid = history['courses']
        if not grid and schedule:
            grid = list({tuple(course.items()): course for course in courses}.values())
        if not grid:
            raise ValueError('未查到可用的课程表，请稍后重试')
        label = next((entry['label'] for entry in history['semesters'] if entry['value'] == semester), semester)
        reference = {'semester': semester, 'label': label, 'courses': grid}
        if reference_reason:
            reference['reason'] = reference_reason
        update.publish(self.account, reference, reference=True)
        return cached

    @staticmethod
    def _historical_reference_reason(semester, semester_start):
        match = re.fullmatch(r'(\d{4})-(\d{4})-([12])-1', semester)
        if not match or int(match[2]) != int(match[1]) + 1:
            return 'unknown_semester'
        try:
            start = date.fromisoformat(semester_start or '')
        except (ValueError, TypeError):
            return 'unknown_semester'
        year = int(match.group(int(match[3])))
        if start.year != year or (start.month >= 7) != (match[3] == '1'):
            return 'different_semester'
        return ''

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
        html = _response_text(response)
        _check_schedule_markup(html)
        return self._parse_weekly_schedule(BeautifulSoup(html, 'html.parser'))

    def _parse_weekly_schedule(self, soup, *, historical=False):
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

        # 部分历年页面只有网格和不含节数列的精简明细，可继续保留网格参考。
        if historical and header_index('节数', '上课节数') is None:
            return {}

        def time_fields(cells):
            return (cell_text(cells, '星期', '上课星期'),
                    self._parse_period(cell_text(cells, '节次', '上课节次')),
                    cell_text(cells, '节数', '上课节数'))

        def valid_time(day, period, length):
            return (day in {'1', '2', '3', '4', '5', '6', '7'}
                    and period.isdecimal() and 1 <= int(period) <= 10
                    and length.isdecimal() and 1 <= int(length) <= 11 - int(period))

        num_cols = len(header_names)
        required_cols = max(i + 1 for i, name in enumerate(header_names) if name not in ('', '备注'))
        week_col_idx = header_index('周次', '上课周次')
        course_name_col_idx = header_index(*_COURSE_NAME_HEADERS)

        schedule_by_week = defaultdict(list)
        unknown_weeks = False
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

            if len(tds) == 1 and (_parse_cell_span(tds[0], 'colspan') > 1
                                  or re.fullmatch(r'(暂无|没有|未查到|无)(数据|课程|课表|记录)[。！!]?',
                                                  _clean_table_text(tds[0]))):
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

            # 不带 rowspan 的续行从周次起填，带备注时可能和少一列备注的新课等宽。
            # 只有周次和时段都能按续行对齐时，才可继承上一门课的身份。
            continuation = False
            if (not had_active_spans and last_course_info.get('课程名') and week_col_idx > 0
                    and required_cols <= week_col_idx + total_row_colspan <= num_cols):
                col_idx = week_col_idx
                candidate = {}
                for cell in tds:
                    candidate[col_idx] = cell
                    col_idx += _parse_cell_span(cell, 'colspan')
                if valid_time(*time_fields(candidate)):
                    try:
                        continuation = bool(self._parse_weeks(cell_text(candidate, '周次', '上课周次')))
                    except ValueError:
                        pass
                if continuation:
                    row_cells = candidate
                    own_cols.update(candidate)

            if not continuation:
                if not had_active_spans and not any(_clean_table_text(cell) for cell in tds):
                    continue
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
                if col_idx < required_cols:
                    raise ValueError(_INCOMPLETE_SCHEDULE)

            raw_course_name = cell_text(row_cells, *_COURSE_NAME_HEADERS)
            raw_week = cell_text(row_cells, '周次', '上课周次')
            if (
                course_name_col_idx in own_cols
                and _normalize_table_header(raw_course_name) in set(_COURSE_NAME_HEADERS)
                and _normalize_table_header(raw_week) in {'周次', '上课周次'}
            ):
                active_spans.clear()
                continue

            if not continuation:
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

            day_str, period_num, duration_str = time_fields(row_cells)
            # 未排课时整组时间字段为空。已有部分排课信息的记录不能静默丢弃。
            if not any((raw_week, day_str, period_num, duration_str)):
                continue
            if (not current_course_info.get('课程名') or not raw_week
                    or not valid_time(day_str, period_num, duration_str)):
                raise ValueError(_INCOMPLETE_SCHEDULE)
            try:
                weeks = self._parse_weeks(raw_week)
            except ValueError as error:
                # 不支持的历年周次格式仅展示网格，数字范围错误则拒绝整份结果。
                if not historical or re.fullmatch(r'[第周0-9,\s-]+', raw_week):
                    raise ValueError(_INCOMPLETE_SCHEDULE) from error
                unknown_weeks = True
                continue
            if not weeks:
                raise ValueError(_INCOMPLETE_SCHEDULE)
            campus_str = cell_text(row_cells, '校区')
            building_str = cell_text(row_cells, '教学楼')
            room_str = cell_text(row_cells, '教室')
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

        # 末行的课程标识仍要求有续行时，闭合的表格本身也可能缺课。
        if course_name_col_idx in active_spans or header_index(*_COURSE_NO_HEADERS) in active_spans:
            raise ValueError(_INCOMPLETE_SCHEDULE)
        if unknown_weeks:
            return {}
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
        html = _response_text(response)
        if include_details:
            _check_schedule_markup(html)
        soup = BeautifulSoup(html, 'html.parser')

        semesters = []
        selected_semester = ''
        for option in soup.select('select[name="zxjxjhh"] option'):
            value = option.get('value', '').strip()
            label = option.get_text(' ', strip=True)
            if value:
                semesters.append({'value': value, 'label': label})
                if option.has_attr('selected'):
                    selected_semester = value

        # 部分旧页面固定选中默认项。仅在请求的学期已从选项消失，且返回页
        # 明确选中另一学期时，拒绝把返回的历史明细当作请求学期的课表。
        if (include_details and semester and selected_semester and selected_semester != semester
                and not any(option['value'] == semester for option in semesters)):
            raise ValueError('教务系统返回的课表学期已变化，请重新更新课表。')

        grid_table = self._find_historical_grid(soup)
        if not grid_table and not (allow_empty or include_details) and (semester or not semesters):
            raise Exception("未找到历年课表网格，学校可能暂未开放课表查询")

        result = {
            'semester': semester or selected_semester,
            'semesters': semesters,
            'courses': self._parse_historical_grid(grid_table, strict=include_details) if grid_table else [],
        }
        if include_details:
            result['weekly_schedule'] = self._parse_weekly_schedule(soup, historical=True)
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
    def _parse_historical_grid(cls, grid_table, *, strict=False):
        period_pattern = re.compile(r'第+\s*([一二三四五六七八九十\d]{1,3})\s*节+')
        courses = []
        day_spans = {}

        for row in grid_table.find_all('tr'):
            if row.find_parent('table') is not grid_table:
                continue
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

            # 星期网格的跨节课程沿用前一行的单元格，横向合并按实际列宽展开。
            day_cells = []
            for cell in cells[period_index + 1:]:
                day_cells.extend([cell] * min(7, _parse_cell_span(cell, 'colspan')))
            if len(day_cells) >= 7:
                day_spans.clear()
            expanded = []
            remaining = iter(day_cells)
            for day in range(7):
                if day in day_spans:
                    periods, cell = day_spans.pop(day)
                else:
                    cell = next(remaining, None)
                    if cell is None:
                        break
                    periods = _parse_cell_span(cell, 'rowspan')
                if periods > 1:
                    day_spans[day] = (periods - 1, cell)
                expanded.append(cell)
            if len(expanded) != 7:
                if strict:
                    raise ValueError(_INCOMPLETE_SCHEDULE)
                continue

            for day, cell in enumerate(expanded, start=1):
                for text in cls._historical_cell_parts(cell):
                    course = cls._parse_historical_course_text(text)
                    if course:
                        course.update({
                            '星期': str(day),
                            '节次': str(period),
                        })
                        courses.append(course)

        if strict and day_spans:
            raise ValueError(_INCOMPLETE_SCHEDULE)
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
                start, end = map(int, part.split('-'))
            else:
                start = end = int(part)
            if not 1 <= start <= end <= 25:
                raise ValueError(_INCOMPLETE_SCHEDULE)
            weeks.extend(range(start, end + 1))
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

    def exam_cx(self, *, update=None):
        from services.exam_cache_service import begin_exam_update

        temporary = current_temporary_session(self.account)
        if self._session_id != (temporary and temporary['session_id']):
            raise RuntimeError('考试查询账号或会话已变更，请重新查询。')
        update = update or begin_exam_update(self.account)
        try:
            return self._fetch_and_publish_exams(update)
        except Exception:
            update.record_failure()
            raise

    def _fetch_and_publish_exams(self, update):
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
        soup = BeautifulSoup(html, 'html.parser')

        exam_table = next(
            (t for t in soup.find_all('table')
             if any('考试名' in th.get_text() and th.find_parent('table') is t
                    for th in t.find_all('th'))),
            None
        )
        if not exam_table:
            raise Exception("未找到考试安排表格，学校可能暂未开放考试查询")

        invalid_table = '考试安排表格不完整，请稍后重试'
        # BeautifulSoup 会自动补齐截断的标签，不能据此判断空表。
        if not re.search(r'</table\s*>', html[html.find('考试名'):], re.I):
            raise ValueError(invalid_table)
        exams_by_week = {}
        header_cells = [th for th in exam_table.find_all('th') if th.find_parent('table') is exam_table]
        unknown_rows = False
        empty_notice = False
        # 行样式不决定是否为考试；只读取该表自己的行和直接单元格。
        for row in exam_table.find_all('tr'):
            if row.find_parent('table') is not exam_table:
                continue
            cols = row.find_all('td', recursive=False)
            if not cols and row.find('th', recursive=False):
                continue
            if len(cols) < 10:
                notice = ''.join(row.stripped_strings)
                if re.fullmatch(
                    r'(?:(?:暂无|没有|未找到|未查询到|查无|无)(?:相关|任何)?(?:考试安排|考试|记录|数据)'
                    r'|共0条(?:记录)?|No items found)[。.!！]?', notice, re.I,
                ):
                    empty_notice = True
                elif len(cols) > 1:
                    raise ValueError(invalid_table)
                else:
                    unknown_rows = True
                continue
            exam = {
                '考试名': cols[0].get_text(strip=True),
                '校区': cols[1].get_text(strip=True),
                '教学楼': cols[2].get_text(strip=True),
                '教室': cols[3].get_text(strip=True),
                '课程': cols[4].get_text(strip=True).replace('&nbsp;', '').strip(),
                '考试周次': cols[5].get_text(strip=True),
                '考试星期': cols[6].get_text(strip=True),
                '考试时间': cols[7].get_text(strip=True),
                '座位号': cols[8].get_text(strip=True),
            }
            exam['位置'] = f"{exam['校区']}{exam['教学楼']}{exam['教室']}"
            week = exam['考试周次']
            if not (exam['课程'] or exam['考试名']):
                raise ValueError(invalid_table)
            exams_by_week.setdefault(week, []).append(exam)

        if not exams_by_week and (unknown_rows or (not empty_notice and len(header_cells) < 10)):
            raise ValueError(invalid_table)
        update.publish(self.account, exams_by_week)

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
        form_values=None,
        page=None,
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
            form_values=form_values,
            page=page,
        )

    def course_selection_selected(self):
        from urp.course_selection import fetch_selected_courses
        return fetch_selected_courses(self)

    def course_selection_drop(self, *, drop_href='', course_id='', course_seq='', record_group=None):
        from urp.course_selection import drop_selected_course
        return drop_selected_course(self, drop_href=drop_href, course_id=course_id, course_seq=course_seq,
                                    record_group=record_group)
