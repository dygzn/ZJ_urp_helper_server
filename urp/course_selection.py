"""URP 网上选课与退课抓取及动态解析模块。"""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests
from bs4 import BeautifulSoup

from urp.login import URPSessionExpiredError


class CourseWriteUnconfirmed(ValueError):
    """已发出选退课操作，必须先重新核对已选列表。"""


_FORBIDDEN_ACTION_TYPES = frozenset({'10'})
_MUTATING_ACTION_TYPES = frozenset({'9', '10'})
_KC_ID_RE = re.compile(r'^[A-Za-z0-9_-]{2,64}$')
_CHECK_DEL_RE = re.compile(r"""checkDel\s*\(\s*['"][^'"]*['"]\s*,\s*['"]([^'"]+)['"]\s*\)""", re.I)
_NOTICE_CALL = re.compile(r"""\s*(?:xs|(?:window\.)?alert)\s*\(\s*(['"])(.*?)\1\s*\)\s*(?:;|$)""", re.S)
_PAGE_TOTAL_RE = re.compile(r'共\s*(\d+)\s*页')
_PAGE_CURRENT_RE = re.compile(r'第\s*(\d+)\s*页')
_CREDITS_TOTAL_RE = re.compile(r'共\s*([0-9]+(?:\.[0-9]+)?)\s*学分')
_REJECTION = re.compile(r'未(?:能|曾|被)?(?:选课|退课|退选)?成功|(?:没有|不|未能|无法|未)(?:选课|退选|退课)|'
                        r'失败|不允许|不能|不可退|未开放|非[选退]课|冲突|余量不足|名额已满')
_TECHNICAL_ERROR = re.compile(r'错误|异常|维护|超时|系统忙|未保存|未提交|未生效|请稍后')
_PAGE_FAILURE = re.compile(r'(?:系统|正在|服务器|教务)(?:正在)?维护|维护中|(?:系统|服务器|数据库)(?:内部|连接)?(?:错误|异常)|'
                           r'(?:选课|退课|退选|提交|保存|操作|处理)(?:提交)?(?:失败|不成功|未成功)|'
                           r'(?:未能?|无法|没有)(?:(?:选课|退选|退课)成功|(?:成功)?(?:保存|提交|生效))')
_SUBMIT_SUCCESS = re.compile(r'(?:恭喜(?:您|你)?[，,]?)?(?:(?:您|你)(?:已)?)?选课成功[！!。.]?')

_FIELD_LABEL_FALLBACKS = {
    'jhxn': '计划学年学期',
    'kcsxdm': '课程属性',
    'kch': '课程号',
    'kcm': '课程名',
    'cxkxh': '课序号',
    'kxh': '课序号',
    'jsm': '教师',
    'kkxsjc': '开课系所',
    'kkxsh': '开课系所',
    'xq': '校区',
    'skxq': '星期',
    'skjc': '节次',
    'yl': '课余量',
    'kclb': '课程类别',
}

_HEADER_MAP = {
    '选择': '_select',
    '操作': '_action',
    '选课志愿': 'priority',
    '计划学年学期': 'plan_term',
    '培养方案': 'scheme_name',
    '开课系所': 'department',
    '开课院系': 'department',
    '课程号': 'course_id',
    '课程名': 'course_name',
    '课程名称': 'course_name',
    '课序号': 'course_seq',
    '学分': 'credits',
    '课程属性': 'course_attr',
    '考试类型': 'exam_type',
    '教师': 'teacher',
    '任课教师': 'teacher',
    '课余量': 'remaining',
    '选课模式': 'mode',
    '选课控制': 'control',
    '选课限制说明': 'restriction',
    '修读方式': 'study_mode',
    '选课状态': 'selection_status',
    '周次': 'weeks',
    '星期': 'weekday',
    '节次': 'period',
    '节数': 'duration',
    '校区': 'campus',
    '教学楼': 'building',
    '教室': 'room',
}

_SCHEDULE_KEYS = ('weeks', 'weekday', 'period', 'duration', 'campus', 'building', 'room')


def _clean_text(value):
    return re.sub(r'\s+', ' ', str(value or '').replace('\xa0', ' ')).strip()


_TABLE_TAG_TOKEN_RE = re.compile(r'<!--.*?-->|<(/?)(table|tr|td|th)\b[^>]*>', re.I | re.S)


def sanitize_urp_table_html(html):
    """丢弃当前表格内多余的孤立 </td> / </th>，防止 html.parser 误闭合外层表格。"""
    if not html:
        return ''
    parts = []
    pos = 0
    # 栈元素表示当前所处 <table> 内是否正打开 <td> / <th>
    table_stack = []
    for match in _TABLE_TAG_TOKEN_RE.finditer(html):
        token = match.group(0)
        if token.startswith('<!--'):
            continue
        is_close = bool(match.group(1))
        tag = match.group(2).lower()
        drop = False

        if tag == 'table':
            if not is_close:
                table_stack.append({'td': False, 'th': False})
            elif table_stack:
                table_stack.pop()
        elif table_stack:
            top = table_stack[-1]
            if tag == 'tr':
                top['td'] = False
                top['th'] = False
            elif tag == 'td':
                if not is_close:
                    top['td'] = True
                    top['th'] = False
                elif top['td']:
                    top['td'] = False
                else:
                    drop = True
            elif tag == 'th':
                if not is_close:
                    top['th'] = True
                    top['td'] = False
                elif top['th']:
                    top['th'] = False
                else:
                    drop = True

        if drop:
            parts.append(html[pos:match.start()])
            pos = match.end()

    parts.append(html[pos:])
    return ''.join(parts)


def _make_soup(html):
    if isinstance(html, BeautifulSoup):
        return html
    return BeautifulSoup(sanitize_urp_table_html(html), 'html.parser')


def _normalize_header(value):
    return re.sub(r'\s+', '', str(value or '').replace('\xa0', ''))


def decode_urp_html(response):
    """按 GB18030/UTF-8 安全解码 URP 响应，避免 Resin 缺省编码导致中文乱码。"""
    if getattr(response, 'status_code', 200) != 200:
        raise ValueError('教务系统未返回完整页面，请刷新核对。')
    content = getattr(response, 'content', None)
    encoding = (getattr(response, 'encoding', None) or '').strip().lower()
    if isinstance(content, (bytes, bytearray)):
        if encoding in ('', 'iso-8859-1', 'latin-1', 'latin1', 'gbk', 'gb2312'):
            for codec in ('gb18030', 'utf-8'):
                try:
                    return bytes(content).decode(codec)
                except UnicodeDecodeError:
                    continue
            return bytes(content).decode('gb18030', errors='replace')
        try:
            return bytes(content).decode(encoding)
        except (LookupError, UnicodeDecodeError):
            return bytes(content).decode('gb18030', errors='replace')
    return getattr(response, 'text', '') or ''


def normalize_xk_relative_url(href, *, allow_mutating=False):
    """校验并规范化指向 xkAction.do 的同源相对路径，阻断任意路径与退课动作。"""
    raw = str(href or '').strip()
    if not raw or raw.startswith('#') or raw.lower().startswith('javascript:'):
        return ''
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return ''
    path = parts.path.lstrip('/')
    if path != 'xkAction.do' or '..' in path:
        return ''
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    for key, value in query_pairs:
        if key == 'actionType':
            val = value.strip()
            if val in _FORBIDDEN_ACTION_TYPES:
                return ''
            if not allow_mutating and val in _MUTATING_ACTION_TYPES:
                return ''
    query = urlencode(query_pairs)
    return f'xkAction.do?{query}' if query else 'xkAction.do'


def normalize_drop_relative_url(href):
    """仅允许指向 xkAction.do 且 actionType=10 的同源退课相对路径。"""
    raw = str(href or '').strip()
    if not raw or raw.startswith('#') or raw.lower().startswith('javascript:'):
        return ''
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return ''
    path = parts.path.lstrip('/')
    if path != 'xkAction.do' or '..' in path:
        return ''
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    action_types = [v.strip() for k, v in query_pairs if k == 'actionType']
    if action_types != ['10']:
        return ''
    identifiers = [v.strip() for k, v in query_pairs if k in ('kcId', 'kch') and v.strip()]
    if not identifiers or not all(_KC_ID_RE.match(v) for v in identifiers):
        return ''
    return f'xkAction.do?{urlencode(query_pairs)}'


def _query_param(href, key):
    parts = urlsplit(href or '')
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if k == key:
            return v.strip()
    return ''


def _strip_html(fragment):
    if not fragment:
        return ''
    return _clean_text(BeautifulSoup(str(fragment), 'html.parser').get_text(' ', strip=True))


def _dedupe_messages(items):
    seen = set()
    result = []
    for item in items:
        text = _clean_text(item)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _complete_tables(html):
    """解析器会自动补上缺失的结束标签，写入核验必须检查原始返回内容。"""
    markup = re.sub(r'<!--.*?-->|<script\b[^>]*>.*?</script\s*>', '', html, flags=re.I | re.S)
    return all(len(re.findall(fr'<{tag}\b', markup, re.I)) == len(re.findall(fr'</{tag}\s*>', markup, re.I))
               for tag in ('form', 'table'))


def extract_urp_messages(soup):
    """提取选课提交结果、页面顶部提示或隐藏 #msg 提示，按纯文本去重返回。"""
    messages = []

    for script in soup.find_all('script'):
        body = script.string or script.get_text() or ''
        # 只认直接输出的提示。注释或未执行的函数体中的成功文案不能作为回执。
        pos = 0
        while match := _NOTICE_CALL.match(body, pos):
            pos = match.end()
            text = _strip_html(match.group(2))
            if text:
                messages.append(text)

    msg_input = soup.find('input', attrs={'id': 'msg'})
    if msg_input:
        val = _clean_text(msg_input.get('value', ''))
        if val:
            messages.append(val)

    for node in soup.select('td.errorTop, .errorTop, .error'):
        text = _clean_text(node.get_text(' ', strip=True))
        if text:
            messages.append(text)

    for font in soup.find_all('font'):
        color = (font.get('color') or '').strip().lower()
        if color not in ('#990000', 'red', '#cc0000', '#ff0000'):
            continue
        if font.find_parent('table', id='user') is not None:
            continue
        if font.find_parent('table', id='tblHead') is not None:
            continue
        text = _clean_text(font.get_text(' ', strip=True))
        if text and text not in ('(主修)', '(辅修)'):
            messages.append(text)

    return _dedupe_messages(messages)


def _has_page_error(soup, messages):
    return bool(soup.select_one('.errorTop, .error')
                or _PAGE_FAILURE.search(soup.get_text(strip=True))
                or any(_TECHNICAL_ERROR.search(m) for m in messages))


def parse_scheme_page(html):
    """解析培养方案选择页；若不是方案选择页则返回空列表。"""
    soup = _make_soup(html)
    radios = soup.find_all('input', attrs={'type': 'radio', 'name': 'fajhh'})
    schemes = []
    for radio in radios:
        fajhh = _clean_text(radio.get('value', ''))
        xdlxdm = _clean_text(radio.get('id', ''))
        if not fajhh:
            continue
        container = radio.find_parent('td') or radio.parent
        name = _clean_text(container.get_text(' ', strip=True)) if container else fajhh
        schemes.append({
            'fajhh': fajhh,
            'xdlxdm': xdlxdm,
            'name': name or fajhh,
        })
    return schemes


def parse_shell_page(html):
    """解析选课外层壳页，提取学期/方案标题、动态 Tab 列表与默认 iframe 路径。"""
    soup = _make_soup(html)
    iframe = soup.find('iframe', attrs={'name': 'inforUpContent'})
    tab_links = [
        a for a in soup.find_all('a', attrs={'name': 'pagelink'})
        if (a.get('target') or '').strip() == 'inforUpContent'
    ]
    if not iframe and not tab_links:
        return None

    default_href = normalize_xk_relative_url(iframe.get('src', '')) if iframe else ''
    tabs = []
    seen_hrefs = set()
    for a in tab_links:
        href = normalize_xk_relative_url(a.get('href', ''))
        label = _clean_text(a.get_text(' ', strip=True))
        if not href or not label or href in seen_hrefs:
            continue
        seen_hrefs.add(href)
        parent_td = a.find_parent('td')
        parent_classes = set(parent_td.get('class', [])) if parent_td else set()
        is_default = ('t_td_bj' in parent_classes) or (bool(default_href) and href == default_href)
        tabs.append({
            'label': label,
            'href': href,
            'action_type': _query_param(href, 'actionType'),
            'is_default': is_default,
        })

    if not default_href and tabs:
        default_tab = next((t for t in tabs if t['is_default']), tabs[0])
        default_href = default_tab['href']

    title = ''
    scheme_title = ''
    head = soup.find('table', id='tblHead')
    if head:
        bold = head.find('b')
        if bold:
            title = _clean_text(bold.get_text(' ', strip=True))
        fonts = [_clean_text(f.get_text(' ', strip=True)) for f in head.find_all('font')]
        scheme_title = ''.join(f for f in fonts if f)

    return {
        'title': title,
        'scheme_title': scheme_title,
        'default_href': default_href,
        'tabs': tabs,
    }


def _extract_control_label(control):
    """从 URP 紧邻表单控件前的文本节点推断字段中文标签。"""
    name = (control.get('name') or '').strip()
    sibling = control.previous_sibling
    chunks = []
    while sibling is not None:
        if isinstance(sibling, str):
            text = _clean_text(sibling)
            if text:
                chunks.append(text)
                break
        else:
            tag = getattr(sibling, 'name', None)
            if tag in ('select', 'input', 'textarea', 'button', 'br'):
                break
            if tag in ('label', 'span', 'b', 'strong', 'font'):
                text = _clean_text(sibling.get_text(' ', strip=True))
                if text:
                    chunks.append(text)
                    break
        sibling = sibling.previous_sibling
    if chunks:
        label = chunks[0].rstrip(':：')
        if label:
            return label
    return _FIELD_LABEL_FALLBACKS.get(name, name)


def _parse_filter_form(soup):
    form = soup.find('form', attrs={'name': 'xkActionFormB'})
    if form is None:
        for candidate in soup.find_all('form'):
            fname = (candidate.get('name') or '').strip()
            if fname in ('xkActionForm', 'xkActionFormA'):
                continue
            action = normalize_xk_relative_url(candidate.get('action', ''))
            if action and candidate.find(['select', 'input']):
                form = candidate
                break
    if form is None:
        return None

    hidden_fields = {}
    fields = []
    for ctrl in form.find_all(['select', 'input']):
        name = (ctrl.get('name') or '').strip()
        if not name:
            continue
        if ctrl.name == 'input':
            itype = (ctrl.get('type') or 'text').strip().lower()
            if itype == 'hidden':
                val = ctrl.get('value', '')
                if name == 'actionType' and str(val).strip() in _MUTATING_ACTION_TYPES:
                    continue
                hidden_fields[name] = val
                continue
            if itype in ('submit', 'button', 'reset', 'image', 'checkbox', 'radio'):
                continue
            fields.append({
                'name': name,
                'label': _extract_control_label(ctrl),
                'type': 'text',
                'value': ctrl.get('value', '') or '',
            })
        elif ctrl.name == 'select':
            options = []
            selected_value = ''
            for opt in ctrl.find_all('option'):
                oval = opt.get('value', '')
                olabel = _clean_text(opt.get_text(' ', strip=True)) or '全部'
                options.append({'value': oval, 'label': olabel})
                if opt.has_attr('selected'):
                    selected_value = oval
            fields.append({
                'name': name,
                'label': _extract_control_label(ctrl),
                'type': 'select',
                'value': selected_value,
                'options': options,
            })

    if not fields:
        return None
    return {
        'action': normalize_xk_relative_url(form.get('action', 'xkAction.do')) or 'xkAction.do',
        'hidden_fields': hidden_fields,
        'fields': fields,
    }


def _parse_pagination(soup):
    form = soup.find('form', attrs={'name': 'xkActionFormA'})
    text = form.get_text(' ', strip=True) if form else soup.get_text(' ', strip=True)
    total_match = _PAGE_TOTAL_RE.search(text)
    current_match = _PAGE_CURRENT_RE.search(text)
    total_pages = int(total_match.group(1)) if total_match else 1
    current_page = int(current_match.group(1)) if current_match else 1
    action_type = ''
    if form:
        at = form.find('input', attrs={'name': 'actionType'})
        if at:
            action_type = _clean_text(at.get('value', ''))
    return {
        'current_page': max(1, current_page),
        'total_pages': max(1, total_pages),
        'action_type': action_type,
        'can_jump': bool(form and form.find('input', attrs={'name': 'pageNumber1'}) and total_pages > 1),
    }


def _parse_rowspan(cell):
    try:
        span = int(cell.get('rowspan') or 1)
        return span if span > 0 else 1
    except (TypeError, ValueError):
        return 1


def _parse_schedule_from_row(row_data):
    slot = {key: row_data.get(key, '') for key in _SCHEDULE_KEYS}
    if any(slot.values()):
        return slot
    return None


def _extract_drop_href(cell):
    for anchor in cell.find_all('a'):
        onclick = anchor.get('onclick') or ''
        match = _CHECK_DEL_RE.search(onclick)
        if match:
            normalized = normalize_drop_relative_url(match.group(1))
            if normalized:
                return normalized
        href = anchor.get('href') or ''
        normalized = normalize_drop_relative_url(href)
        if normalized:
            return normalized
    return ''


def _parse_course_table(table, *, allow_select=True, allow_drop=False):
    """按表头名动态解析课程表，兼容 rowspan 多时间段、截断限制说明与脏标签。"""
    if table is None:
        return [], []

    header_row = None
    thead = table.find('thead')
    if thead:
        header_row = thead.find('tr')
    if header_row is None:
        for tr in table.find_all('tr'):
            if tr.find_parent('table') is not table:
                continue
            if tr.find('th'):
                header_row = tr
                break
    if header_row is None:
        return [], []

    raw_headers = [_normalize_header(c.get_text(' ', strip=True)) for c in header_row.find_all(['th', 'td'], recursive=False)]
    columns = [_HEADER_MAP.get(h, h or f'col_{idx}') for idx, h in enumerate(raw_headers)]
    if not columns:
        return [], []

    courses = []
    # active_spans: col_index -> remaining_rows_count
    active_spans = {}
    current_course = None

    for tr in table.find_all('tr'):
        if tr.find_parent('table') is not table:
            continue
        if tr.find_parent('thead') is not None or tr is header_row:
            continue
        cells = tr.find_all('td', recursive=False)
        if not cells:
            continue

        row_cells = {}
        col_idx = 0
        cell_iter = iter(cells)
        while col_idx < len(columns):
            if active_spans.get(col_idx, 0) > 0:
                active_spans[col_idx] -= 1
                col_idx += 1
                continue
            cell = next(cell_iter, None)
            if cell is None:
                break
            row_cells[col_idx] = cell
            span = _parse_rowspan(cell)
            if span > 1:
                active_spans[col_idx] = span - 1
            col_idx += 1

        # 如果行首没有课程主键（说明是上一门课的 rowspan 续行，仅含上课时间/地点）
        has_primary = any(
            columns[idx] in ('course_id', 'course_name', '_select')
            for idx in row_cells
            if idx < len(columns)
        )
        if not has_primary and current_course is not None:
            sub_data = {}
            for idx, cell in row_cells.items():
                key = columns[idx]
                sub_data[key] = _clean_text(cell.get_text(' ', strip=True))
            slot = _parse_schedule_from_row(sub_data)
            if slot:
                current_course['schedules'].append(slot)
            continue

        item = {
            'kc_id': '',
            'selectable': False,
            'disabled': False,
            'droppable': False,
            'drop_href': '',
            'course_id': '',
            'course_name': '',
            'course_seq': '',
            'credits': '',
            'course_attr': '',
            'exam_type': '',
            'teacher': '',
            'remaining': '',
            'remaining_num': None,
            'mode': '',
            'control': '',
            'restriction': '',
            'plan_term': '',
            'scheme_name': '',
            'department': '',
            'study_mode': '',
            'selection_status': '',
            'priority': '',
            'schedules': [],
            'extra': {},
        }
        row_schedule_data = {}

        for idx, cell in row_cells.items():
            key = columns[idx]
            raw_header = raw_headers[idx]
            if key == '_action' or (allow_drop and key == 'col_0'):
                if allow_drop:
                    drop_href = _extract_drop_href(cell)
                    if drop_href:
                        item['droppable'] = True
                        item['drop_href'] = drop_href
                continue
            if key == '_select':
                if allow_select:
                    checkbox = cell.find('input', attrs={'type': 'checkbox', 'name': 'kcId'})
                    if checkbox is not None:
                        kc_val = _clean_text(checkbox.get('value', ''))
                        if kc_val:
                            item['kc_id'] = kc_val
                            item['selectable'] = True
                            item['disabled'] = checkbox.has_attr('disabled')
                continue
            if key == 'restriction':
                alt_span = cell.select_one('a.alt span')
                text = _clean_text(alt_span.get_text(' ', strip=True)) if alt_span else _clean_text(cell.get_text(' ', strip=True))
                item['restriction'] = text.rstrip(';；').strip()
                continue
            text = _clean_text(cell.get_text(' ', strip=True))
            if key in _SCHEDULE_KEYS:
                row_schedule_data[key] = text
            elif key in item:
                item[key] = text
            elif raw_header and text:
                item['extra'][raw_header] = text

        if allow_drop and (not item['course_id'] or not item['course_name']):
            # 维护通知、被截断的课程行不能作为“名单已空”的证据。
            text = _normalize_header(tr.get_text(' ', strip=True))
            if len(cells) == 1 and re.fullmatch(r'(?:暂无|没有|无)(?:已选)?(?:课程|记录|数据)[。！!]?', text):
                continue
            return [], []
        if not item['course_id'] and not item['course_name']:
            continue

        if not item['kc_id'] and item['course_id'] and item['course_seq']:
            item['kc_id'] = f"{item['course_id']}_{item['course_seq']}"

        if item['remaining']:
            try:
                item['remaining_num'] = int(item['remaining'])
            except ValueError:
                item['remaining_num'] = None

        slot = _parse_schedule_from_row(row_schedule_data)
        if slot:
            item['schedules'].append(slot)

        courses.append(item)
        current_course = item

    return courses, raw_headers


def parse_course_list_page(html):
    """解析单个选课列表页（兼容方案课程、校任选、自由选择等任意选课类型）。"""
    soup = _make_soup(html)
    messages = extract_urp_messages(soup)

    submit_form = soup.find('form', attrs={'name': 'xkActionForm'})
    table = submit_form.find('table', id='user') if submit_form else None
    if table is None and submit_form is not None:
        table = submit_form.find('table', class_='displayTag')
    if table is None:
        table = soup.find('table', id='user') or soup.find('table', class_='displayTag')

    pre_action_type = ''
    submit_action_type = '9'
    act = None
    if submit_form:
        pre = submit_form.find('input', attrs={'name': 'preActionType'})
        act = submit_form.find('input', attrs={'name': 'actionType'})
        if pre:
            pre_action_type = _clean_text(pre.get('value', ''))
        if act:
            val = _clean_text(act.get('value', ''))
            if val.isdigit() and val not in _FORBIDDEN_ACTION_TYPES:
                submit_action_type = val

    title = ''
    head = soup.find('table', id='tblHead')
    if head:
        bold = head.find('b')
        if bold:
            title = _clean_text(bold.get_text(' ', strip=True))
    if not title and soup.title:
        title = _clean_text(soup.title.get_text(' ', strip=True))

    courses, raw_headers = _parse_course_table(table, allow_select=True)
    filter_form = _parse_filter_form(soup)
    pagination = _parse_pagination(soup)

    columns = {_HEADER_MAP.get(h) for h in raw_headers}
    recognized = {'course_id', 'course_name'} <= columns
    has_selection_surface = bool(recognized or (filter_form and filter_form['fields']))
    # 表头、提交表单与可选项须属于同一页面。
    page_error = _has_page_error(soup, messages)
    can_submit = bool(
        recognized and submit_form and table.find_parent('form') is submit_form
        and '_select' in columns
        and normalize_xk_relative_url(submit_form.get('action') or 'xkAction.do', allow_mutating=True)
        and (not act or _clean_text(act.get('value')) == submit_action_type)
        and not page_error
    )
    return {
        'has_selection_surface': has_selection_surface,
        'can_submit': can_submit,
        'page_error': page_error,
        'page_title': title,
        'messages': messages,
        'courses': courses,
        'headers': raw_headers,
        'filter_form': filter_form,
        'pagination': pagination,
        'submit': {
            'pre_action_type': pre_action_type,
            'action_type': submit_action_type,
        },
    }


def parse_selected_courses_page(html):
    """解析已选课程页（actionType=7），包含可退状态、合法退课路径与总学分。"""
    soup = _make_soup(html)
    messages = extract_urp_messages(soup)

    sections = []
    # URP actionType=7 依次以 tblHead 标题 + titleTop2 表格呈现：选中课程 / 志愿课程 / 待抽签课程
    parts = soup.find_all('table', id=['tblHead', 'user'])
    heads = [part for part in parts if part['id'] == 'tblHead']
    tables = [part for part in parts if part['id'] == 'user']
    # 标题和表格错位时，不能把后一个分组的空表当成目标分组。
    paired = not heads or [part['id'] for part in parts] == ['tblHead', 'user'] * len(tables)
    verified = (bool(tables) and paired and not _has_page_error(soup, messages)
                and not any(_REJECTION.search(m) for m in messages)
                and _complete_tables(html))
    has_main = False
    titles = set()
    for idx, table in enumerate(tables):
        label = ''
        if idx < len(heads):
            bold = heads[idx].find('b')
            if bold:
                label = _clean_text(bold.get_text(' ', strip=True))
        # 多表时序号会随分组缺失而变化，不能充当分组身份。
        if len(tables) > 1 and (not label or label in titles):
            verified = False
        titles.add(label)
        if not label:
            label = f'已选分组 {idx + 1}'
        if (('选中课程' in label or '已选课程' in label) and not re.search('志愿|抽签', label)
                or (len(tables) == 1 and label == '已选分组 1')):
            has_main = True
        courses, headers = _parse_course_table(table, allow_select=False, allow_drop=True)
        columns = {_HEADER_MAP.get(h) for h in headers}
        if (not {'course_id', 'course_name'} <= columns or '_select' in columns
                or not ('_action' in columns or 'selection_status' in columns
                        or any(word in label for word in ('选中', '已选课程', '志愿', '抽签')))):
            verified = False
        sections.append({
            'title': label,
            'courses': courses,
        })

    body_text = soup.get_text(' ', strip=True)
    credits_match = _CREDITS_TOTAL_RE.search(body_text)
    total_credits = credits_match.group(1) if credits_match else ''

    return {
        'verified': verified and has_main,
        'messages': messages,
        'total_credits': total_credits,
        'sections': sections,
        'total_count': sum(len(s['courses']) for s in sections),
    }


def _extract_unavailable_reason(html, messages):
    if messages:
        return '；'.join(messages)
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup(['script', 'style', 'noscript']):
        tag.decompose()
    text = _clean_text(soup.get_text(' ', strip=True))
    if text and len(text) <= 200:
        return text
    return '当前暂未开放选课，请以学校教务通知为准。'


def _build_headers(referer):
    return {
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        'Connection': 'keep-alive',
        'Referer': referer,
        'Upgrade-Insecure-Requests': '1',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36',
    }


def _open_selection_context(query, fajhh='', xdlxdm=''):
    """进入网上选课入口，必要时自动初始化培养方案会话。"""
    entry_url = f'{query.url}xkAction.do?yzxh={query.account}'
    entry_resp = query._request(
        'GET',
        f'{query.url}xkAction.do',
        params={'yzxh': query.account},
        headers=_build_headers(f'{query.url}menu/menu.jsp'),
        verify=False,
        timeout=15,
    )
    entry_html = decode_urp_html(entry_resp)
    entry_page = _make_soup(entry_html)
    schemes = parse_scheme_page(entry_page)

    if schemes:
        chosen = None
        req_fajhh = str(fajhh or '').strip()
        req_xdlxdm = str(xdlxdm or '').strip()
        if req_fajhh:
            chosen = next(
                (s for s in schemes if s['fajhh'] == req_fajhh and (not req_xdlxdm or s['xdlxdm'] == req_xdlxdm)),
                None,
            )
            if chosen is None:
                raise ValueError('所选培养方案不存在或已变更，请刷新页面后重试。')
        else:
            chosen = schemes[0]

        shell_params = {'actionType': '-1', 'fajhh': chosen['fajhh']}
        if chosen['xdlxdm']:
            shell_params['xdlxdm'] = chosen['xdlxdm']
        shell_resp = query._request(
            'GET',
            f'{query.url}xkAction.do',
            params=shell_params,
            headers=_build_headers(entry_url),
            verify=False,
            timeout=15,
        )
        shell_html = decode_urp_html(shell_resp)
        shell_url = getattr(shell_resp, 'url', '') or f"{query.url}xkAction.do?{urlencode(shell_params)}"
        return {
            'schemes': schemes,
            'active_scheme': chosen,
            'html': shell_html,
            'document': _make_soup(shell_html),
            'url': shell_url,
        }

    return {
        'schemes': [],
        'active_scheme': None,
        'html': entry_html,
        'document': entry_page,
        'url': getattr(entry_resp, 'url', '') or entry_url,
    }


def _check_list_page(result, parsed, html, submit_ids):
    if not parsed['has_selection_surface'] or parsed['page_error']:
        result.update(available=False, courses=[], filter_form=None,
                      message=_extract_unavailable_reason(html, parsed['messages']))
    elif submit_ids is not None:
        active = {row['kc_id'] for row in parsed['courses'] if row['selectable'] and not row['disabled']}
        if not (parsed['can_submit'] and _complete_tables(html) and active.issuperset(submit_ids)):
            result.update(available=False, courses=[],
                          message='选课表单或可选课程已变化，本次未提交，请刷新可选列表。')
    return result


def fetch_course_selection_overview(query, *, fajhh='', xdlxdm='', tab_href='', page=None, submit_ids=None):
    """动态加载当前开放的网上选课默认页（或指定方案/分类 Tab/页码）。"""
    ctx = _open_selection_context(query, fajhh=fajhh, xdlxdm=xdlxdm)
    shell = parse_shell_page(ctx['document'])

    if shell is not None:
        tabs = shell['tabs']
        target_href = shell['default_href']
        if tab_href:
            normalized = normalize_xk_relative_url(tab_href, allow_mutating=False)
            allowed = {t['href'] for t in tabs}
            if shell['default_href']:
                allowed.add(shell['default_href'])
            if not normalized or normalized not in allowed:
                raise ValueError('请求的选课分类不可用，请刷新可选列表。')
            target_href = normalized

        if not target_href:
            messages = extract_urp_messages(BeautifulSoup(ctx['html'], 'html.parser'))
            return {
                'available': False,
                'message': _extract_unavailable_reason(ctx['html'], messages),
                'schemes': ctx['schemes'],
                'active_scheme': ctx['active_scheme'],
                'term_title': shell['title'],
                'scheme_title': shell['scheme_title'],
                'tabs': tabs,
                'active_tab_href': '',
                'page_title': '',
                'messages': messages,
                'courses': [],
                'filter_form': None,
                'pagination': {'current_page': 1, 'total_pages': 1, 'action_type': '', 'can_jump': False},
                'submit': {'pre_action_type': '', 'action_type': '9'},
            }

        list_url = f'{query.url}{target_href}'
        list_resp = query._request(
            'GET',
            list_url,
            headers=_build_headers(ctx['url']),
            verify=False,
            timeout=15,
        )
        list_html = decode_urp_html(list_resp)
        parsed = parse_course_list_page(list_html)

        if page is not None and int(page) > 1:
            at = parsed['pagination'].get('action_type') or _query_param(target_href, 'actionType')
            if at and at.isdigit() and at not in _MUTATING_ACTION_TYPES:
                page_resp = _post_gbk_form(
                    query,
                    'xkAction.do',
                    [('pageNumber1', str(int(page))), ('actionType', at)],
                    referer=list_url,
                )
                list_html = decode_urp_html(page_resp)
                parsed = parse_course_list_page(list_html)
    else:
        target_href = ''
        list_html = ctx['html']
        parsed = parse_course_list_page(ctx['document'])

    # 直接返回的页面与 iframe 必须执行相同检查。仅查询时也允许只有筛选器的页面。
    result = _format_overview_response(ctx, shell, target_href, parsed)
    return _check_list_page(result, parsed, list_html, submit_ids)


def _format_overview_response(ctx, shell, active_tab_href, parsed):
    tabs = shell['tabs'] if shell else []
    return {
        'available': True,
        'message': '',
        'schemes': ctx['schemes'],
        'active_scheme': ctx['active_scheme'],
        'term_title': shell['title'] if shell else '',
        'scheme_title': shell['scheme_title'] if shell else '',
        'tabs': tabs,
        'active_tab_href': active_tab_href,
        'page_title': parsed['page_title'],
        'messages': parsed['messages'],
        'courses': parsed['courses'],
        'filter_form': parsed['filter_form'],
        'pagination': parsed['pagination'],
        'submit': parsed['submit'],
    }


def _post_gbk_form(query, relative_action, pairs, *, referer, write=False):
    safe_action = normalize_xk_relative_url(relative_action, allow_mutating=True)
    if not safe_action:
        raise ValueError('无效的选课请求路径。')
    encoded = urlencode(pairs, encoding='gb18030', errors='ignore')
    headers = _build_headers(referer)
    headers['Content-Type'] = 'application/x-www-form-urlencoded'
    return query._request(
        'POST',
        f'{query.url}{safe_action}',
        data=encoded.encode('ascii'),
        headers=headers,
        allow_redirects=not write,
        verify=False,
        timeout=15,
    )


def filter_course_selection(query, *, fajhh='', xdlxdm='', tab_href='', form_values=None, page=None, submit_ids=None):
    """按当前页面动态提供的筛选表单或页码执行查询（仅只读查询，严禁提交/退课）。"""
    overview = fetch_course_selection_overview(query, fajhh=fajhh, xdlxdm=xdlxdm, tab_href=tab_href)
    if not overview['available']:
        return overview

    referer = f"{query.url}{overview['active_tab_href']}" if overview['active_tab_href'] else f'{query.url}xkAction.do'
    parsed = None
    has_filter_values = isinstance(form_values, dict) and any(str(v or '').strip() for v in form_values.values())

    if (page is None or has_filter_values) and overview.get('filter_form'):
        filter_form = overview['filter_form']
        submitted = form_values if isinstance(form_values, dict) else {}
        allowed_fields = {f['name'] for f in filter_form['fields']}
        pairs = []
        for field in filter_form['fields']:
            name = field['name']
            val = submitted.get(name, field.get('value', ''))
            pairs.append((name, '' if val is None else str(val)))
        for hname, hval in filter_form['hidden_fields'].items():
            if hname in allowed_fields:
                continue
            if hname == 'actionType' and str(hval).strip() in _MUTATING_ACTION_TYPES:
                raise ValueError('不允许的查询动作。')
            pairs.append((hname, '' if hval is None else str(hval)))
        resp = _post_gbk_form(query, filter_form['action'], pairs, referer=referer)
        html = decode_urp_html(resp)
        parsed = parse_course_list_page(html)
        if not parsed['has_selection_surface'] or parsed['page_error']:
            return _check_list_page(overview, parsed, html, submit_ids)

    if page is not None:
        try:
            page_num = int(page)
        except (TypeError, ValueError):
            raise ValueError('页码格式不正确。')
        if page_num < 1:
            raise ValueError('页码必须大于等于 1。')
        if page_num > 1 or parsed is None:
            pagination = (parsed or overview).get('pagination') or {}
            at = pagination.get('action_type') or _query_param(overview['active_tab_href'], 'actionType')
            if not at or not at.isdigit() or at in _MUTATING_ACTION_TYPES:
                raise ValueError('当前页面不支持翻页查询。')
            resp = _post_gbk_form(query, 'xkAction.do', [('pageNumber1', str(page_num)), ('actionType', at)], referer=referer)
            html = decode_urp_html(resp)
            parsed = parse_course_list_page(html)

    if parsed is None:
        if submit_ids is not None:
            raise ValueError('选课筛选条件已变化，本次未提交，请刷新可选列表。')
        return overview

    result = {
        **overview,
        'page_title': parsed['page_title'] or overview['page_title'],
        'messages': parsed['messages'],
        'courses': parsed['courses'],
        'filter_form': parsed['filter_form'] or overview['filter_form'],
        'pagination': parsed['pagination'],
        'submit': parsed['submit'],
    }
    return _check_list_page(result, parsed, html, submit_ids)


def submit_course_selection(
    query,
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
    """提交选课（POST /xkAction.do），自动保障方案 Session 并返回教务提示与最新列表。"""
    if not isinstance(kc_ids, list) or not kc_ids:
        raise ValueError('请至少选择一门课程后再提交。')

    normalized_ids = []
    seen = set()
    for raw in kc_ids:
        value = str(raw or '').strip()
        if not _KC_ID_RE.match(value):
            raise ValueError('课程编号格式不正确，请刷新课程列表后重试。')
        if value not in seen:
            seen.add(value)
            normalized_ids.append(value)
    if len(normalized_ids) > 20:
        raise ValueError('单次最多同时提交 20 门课程。')

    # 此时尚未提交，读失败和写入结果不明要区分处理。
    try:
        context = dict(fajhh=fajhh, xdlxdm=xdlxdm, tab_href=tab_href, submit_ids=normalized_ids)
        if page is not None or form_values is not None:
            overview = filter_course_selection(query, form_values=form_values, page=page, **context)
        else:
            overview = fetch_course_selection_overview(query, **context)
    except URPSessionExpiredError:
        raise
    except requests.RequestException as exc:
        raise ValueError('无法读取可选课程，本次未提交，请刷新可选列表。') from exc
    if not overview['available']:
        return {
            'selected_ok': False,
            'messages': [overview['message']],
            'overview': overview,
        }

    resolved_pre = str(pre_action_type or '').strip() or overview['submit'].get('pre_action_type', '')
    if not resolved_pre:
        resolved_pre = _query_param(overview['active_tab_href'], 'actionType')
    if resolved_pre and not resolved_pre.isdigit():
        raise ValueError('选课来源参数无效，请刷新页面后重试。')

    resolved_action = str(submit_action_type or '').strip() or overview['submit'].get('action_type', '') or '9'
    if not resolved_action.isdigit() or resolved_action in _FORBIDDEN_ACTION_TYPES:
        raise ValueError('选课提交参数无效，禁止执行非选课操作。')
    if (resolved_action != (overview['submit'].get('action_type') or '9')
            or (overview['submit'].get('pre_action_type') and resolved_pre != overview['submit']['pre_action_type'])):
        raise ValueError('当前选课表单已变化，本次未提交，请刷新可选列表。')

    referer = f"{query.url}{overview['active_tab_href']}" if overview['active_tab_href'] else f'{query.url}xkAction.do'
    pairs = [('kcId', kc_id) for kc_id in normalized_ids]
    if resolved_pre:
        pairs.append(('preActionType', resolved_pre))
    pairs.append(('actionType', resolved_action))

    from services.course_write_guard import check_write_binding
    check_write_binding()
    try:
        resp = _post_gbk_form(query, 'xkAction.do', pairs, referer=referer, write=True)
        html = decode_urp_html(resp) if resp.status_code == 200 else ''
        parsed = parse_course_list_page(html)
    except URPSessionExpiredError as exc:
        # 已发送写请求，不能由通用登录装饰器重复提交。
        raise CourseWriteUnconfirmed('选课结果尚未确认，请重新登录后刷新已选课程核对。') from exc
    except ValueError as exc:
        raise CourseWriteUnconfirmed('无法解析选课结果，请先刷新已选课程核对。') from exc
    messages = parsed['messages']
    rejected = any(_REJECTION.search(m) for m in messages)
    positive = any(_SUBMIT_SUCCESS.fullmatch(_normalize_header(m)) for m in messages)
    ambiguous = parsed['page_error'] or not _complete_tables(html)
    selected_ok = positive and not rejected and not ambiguous
    needs_verification = not selected_ok and (ambiguous or not rejected or positive or len(normalized_ids) > 1)
    if needs_verification:
        messages = ['选课结果尚未确认，请先查看已选课程核对。', *messages]

    refreshed_overview = {
        **overview,
        'page_title': parsed['page_title'] or overview['page_title'],
        'messages': messages,
        'courses': parsed['courses'],
        'filter_form': parsed['filter_form'] or overview['filter_form'],
        'pagination': parsed['pagination'],
        'submit': parsed['submit'],
    }
    return {
        'selected_ok': selected_ok,
        'needs_verification': needs_verification,
        'messages': messages,
        'overview': refreshed_overview if parsed['has_selection_surface'] else None,
    }


def fetch_selected_courses(query):
    """查询当前已选课程、志愿课程、待抽签课程、可退标识与总学分。"""
    resp = query._request(
        'GET',
        f'{query.url}xkAction.do',
        params={'actionType': '7', 'yzxh': query.account},
        headers=_build_headers(f'{query.url}menu/menu.jsp'),
        verify=False,
        timeout=15,
    )
    html = decode_urp_html(resp)
    selected = parse_selected_courses_page(html)
    if not selected['verified']:
        raise ValueError('未能读取有效的已选课程列表，请稍后刷新核对。')
    return selected


def _find_matching_droppable(selected_data, *, drop_href='', course_id='', course_seq=''):
    matches = []
    for section in selected_data.get('sections') or []:
        for course in section.get('courses') or []:
            if not course.get('droppable') or not course.get('drop_href'):
                continue
            if drop_href and course['drop_href'] != drop_href:
                continue
            if course_id and course_id not in (course['course_id'], course['kc_id']):
                continue
            if course_seq and course_seq != course['course_seq']:
                continue
            matches.append(course)
    return matches[0] if len(matches) == 1 else None


def _course_still_selected(selected_data, target):
    target_href = target.get('drop_href') or ''
    target_id = target.get('course_id') or ''
    target_seq = target.get('course_seq') or ''
    for section in selected_data.get('sections') or []:
        for course in section.get('courses') or []:
            if target_href and course.get('drop_href') == target_href:
                return True
            if target_id and course.get('course_id') == target_id and (
                not target_seq or not course.get('course_seq') or course['course_seq'] == target_seq
            ):
                return True
    return False


def drop_selected_course(query, *, drop_href='', course_id='', course_seq='', record_group=None):
    """执行退课：先拉取实时 actionType=7 做白名单核对，再发起 actionType=10 并核验结果。"""
    normalized_href = normalize_drop_relative_url(drop_href) if drop_href else ''
    clean_course_id = str(course_id or '').strip()
    if drop_href and not normalized_href:
        raise ValueError('退课参数无效，请刷新已选课程后重试。')
    if not normalized_href and (not clean_course_id or not _KC_ID_RE.match(clean_course_id)):
        raise ValueError('请指定需要退选的课程。')

    try:
        before = fetch_selected_courses(query)
    except URPSessionExpiredError:
        raise
    except requests.RequestException as exc:
        raise ValueError('未能读取已选课程，本次未执行退课，请刷新已选课程。') from exc
    target = _find_matching_droppable(
        before,
        drop_href=normalized_href,
        course_id=clean_course_id,
        course_seq=course_seq,
    )
    if target is None:
        raise ValueError('该课程当前不可退选或已不在已选列表中，请刷新已选课程核对。')

    group = next(section['title'] for section in before['sections'] if target in section['courses'])
    if record_group is not None:
        record_group(group)
    from services.course_write_guard import check_write_binding
    check_write_binding()
    referer = f'{query.url}xkAction.do?actionType=7&yzxh={query.account}'
    try:
        resp = query._request(
            'GET',
            f"{query.url}{target['drop_href']}",
            headers=_build_headers(referer),
            allow_redirects=False,
            verify=False,
            timeout=15,
        )
        after = parse_selected_courses_page(decode_urp_html(resp) if resp.status_code == 200 else '')
    except URPSessionExpiredError as exc:
        # 已发送写请求，不能由通用登录装饰器重复提交。
        raise CourseWriteUnconfirmed('退课结果尚未确认，请重新登录后刷新已选课程核对。') from exc
    except ValueError as exc:
        raise CourseWriteUnconfirmed('无法解析退课结果，请先刷新已选课程核对。') from exc
    messages = list(after.get('messages') or [])
    # 只返回志愿课程、缺少目标分组，或错把维护页当成空表，都不能证明退课成功。
    verified = after['verified'] and any(s['title'] == group for s in after['sections'])
    rejected = any(_REJECTION.search(msg) for msg in messages)
    dropped_ok = verified and not _course_still_selected(after, target) and not rejected

    course_label = target.get('course_name') or target.get('course_id') or '该课程'
    if dropped_ok:
        if not messages:
            messages = [f'已成功退选「{course_label}」。']
    elif not verified or not rejected:
        messages.insert(0, '未能确认退课是否生效，请先刷新已选课程核对。')

    return {
        'dropped_ok': dropped_ok,
        'needs_verification': not verified or (not dropped_ok and not rejected),
        'messages': messages,
        'selected': after if verified else before,
    }
