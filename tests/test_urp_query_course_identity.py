"""成绩与当前课表教学班标识（course_no / course_seq）离线解析与消费端兼容回归测试。

全部在本地临时目录与离线响应下执行，不访问外网或真实教务系统。
"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from bs4 import BeautifulSoup

from services import urp_service
from services.personal_schedule_service import identify_schedule
from urp.query import GradePageError, URP_query


def _make_response(html, *, status=200, url='https://urp.example/gradeLnAllAction.do'):
    resp = requests.Response()
    resp.status_code = status
    resp.url = url
    resp.encoding = 'utf-8'
    resp._content = html.encode('utf-8')
    return resp


def _build_table(headers, rows, *, table_attrs='class="displayTag" id="user"', use_thead=True, header_tag='th'):
    head_cells = ''.join(f'<{header_tag}>{h}</{header_tag}>' for h in headers)
    head_html = f'<thead><tr>{head_cells}</tr></thead>' if use_thead else f'<tr>{head_cells}</tr>'
    body_rows = ''.join(
        '<tr>' + ''.join(f'<td>{cell}</td>' for cell in row) + '</tr>'
        for row in rows
    )
    body_html = f'<tbody>{body_rows}</tbody>' if use_thead else body_rows
    return f'<table {table_attrs}>{head_html}{body_html}</table>'


class UrpQueryCourseIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.temp_dir / 'config.json').write_text(json.dumps({'semester_start': '2026-09-07'}))
        self.enterContext(patch('services.config_service.CONFIG_FILE', str(self.temp_dir / 'config.json')))
        self.enterContext(patch('urp.query.load_user_cookies', return_value=({}, None)))
        for module in ('urp.query', 'services.urp_service'):
            self.enterContext(patch(
                f'{module}.user_data_file',
                side_effect=lambda _account, name: str(self.temp_dir / name),
            ))
        self.query = URP_query('https://urp.example/', '2415108100')
        self.addCleanup(self.query.x.close)

    def test_current_semester_preserves_fields_leading_zeros_and_handles_shifted_columns(self):
        # 覆盖 12 列本学期成绩结构（含课堂最高/最低/平均分、名次等列偏移）及前导零
        headers = (
            '课程号', '课序号', '课程名', '英文课程名', '学分', '课程属性',
            '课堂最高分', '课堂最低分', '课堂平均分', '成绩', '名次', '未通过原因',
        )
        rows = [
            ('001024', '01', '高等数学A(一)', 'Calculus I', '4.0', '必修', '99', '45', '78.5', '93', '5', ''),
            ('008005', '002', '大学物理实验', 'Physics Lab', '1.5', '必修', '96', '60', '84.0', '0', '30', '&nbsp;'),
        ]
        html = f'<html><body><table><tr><td>{_build_table(headers, rows)}</td></tr></table></body></html>'
        with patch.object(self.query, '_request', return_value=_make_response(html)):
            result = self.query.score_current_semester()

        self.assertEqual(result, [
            {
                '课程名': '高等数学A(一)',
                '学分': '4.0',
                '成绩': '93',
                'course_no': '001024',
                'course_seq': '01',
            },
            {
                '课程名': '大学物理实验',
                '学分': '1.5',
                '成绩': '0',
                'course_no': '008005',
                'course_seq': '002',
            },
        ])

    def test_current_semester_prefers_total_score_and_never_confuses_row_index_or_english_name(self):
        headers = (
            '序号', '英文课程名', '课程代码', '课序号', '课程名称',
            '学分', '平时成绩', '考试成绩', '总成绩',
        )
        rows = [
            ('1', 'Linear Algebra', '&nbsp;002030&nbsp;', ' 00 ', '线性代数', '3.0', '95', '84', '88'),
        ]
        html = _build_table(headers, rows, use_thead=False, header_tag='td')
        with patch.object(self.query, '_request', return_value=_make_response(html)):
            result = self.query.score_current_semester()

        self.assertEqual(result, [{
            '课程名': '线性代数',
            '学分': '3.0',
            '成绩': '88',
            'course_no': '002030',
            'course_seq': '00',
        }])

    def test_semester_grades_preserve_same_name_courses_and_missing_untrusted_columns_are_empty_strings(self):
        sem_a = '2026-2027学年秋(两学期)'
        sem_b = '2025-2026学年春(两学期)'
        sem_empty = '2025-2026学年秋(两学期)'

        # sem_a: 标准 7 列（无“是否学位课”列）且含两门同名课程（不同课序号与不同课程号）
        table_a = _build_table(
            ('课程号', '课序号', '课程名', '英文课程名', '学分', '课程属性', '成绩'),
            [
                ('005011', '01', '大学体育', 'PE', '1.0', '必修', '85'),
                ('005011', '02', '大学体育', 'PE', '1.0', '必修', '91'),
                ('005099', '01', '大学体育', 'PE Club', '1.0', '任选', '优秀'),
            ],
        )
        # sem_b: 非标准表头（仅含“序号”“代码”，缺少明确“课程号”“课序号”列）——缺可信字段留空不猜测
        table_b = _build_table(
            ('序号', '代码', '课程名', '性质', '学分', '学时', '方式', '成绩'),
            [
                ('1', 'math01', '复变函数', '必修', '2.5', '40', '考试', '87'),
            ],
        )
        html = (
            f'<a name="{sem_a}"></a><div>{table_a}</div>'
            f'<a name="{sem_b}"></a><div>{table_b}</div>'
            f'<a name="{sem_empty}"></a><p>暂无成绩记录</p>'
        )
        with patch.object(self.query, '_request', return_value=_make_response(html)):
            self.assertEqual(self.query.get_semesters(), [sem_a, sem_b, sem_empty])
            courses_a = self.query.score_by_semester(sem_a)
            courses_b = self.query.score_by_semester(sem_b)
            courses_empty = self.query.score_by_semester(sem_empty)

        self.assertEqual(len(courses_a), 3)
        self.assertEqual(
            [(c['课程名'], c['course_no'], c['course_seq'], c['成绩']) for c in courses_a],
            [
                ('大学体育', '005011', '01', '85'),
                ('大学体育', '005011', '02', '91'),
                ('大学体育', '005099', '01', '优秀'),
            ],
        )
        self.assertEqual(courses_b, [{
            '课程名': '复变函数',
            '学分': '2.5',
            '成绩': '87',
            'course_no': '',
            'course_seq': '',
        }])
        self.assertIsInstance(courses_b[0]['course_no'], str)
        self.assertIsInstance(courses_b[0]['course_seq'], str)
        self.assertEqual(courses_empty, [])

    def test_failed_grades_cover_current_and_past_with_unclosed_outer_layout_and_retakes(self):
        headers = (
            '序号', '课程号', '课序号', '课程名', '英文课程名',
            '学分', '课程属性', '是否学位课', '成绩', '考试时间', '特殊原因',
        )
        current_table = _build_table(
            headers,
            [('1', '003102', '03', '信号与系统', '', '3.5', '必修', '是', '52&nbsp;', '20260620', '')],
            table_attrs='class="displayTag striped"',
        )
        past_table = _build_table(
            headers,
            [
                ('1', '003102', '01', '信号与系统', '', '3.5', '必修', '是', '48', '20250618', ''),
                ('2', '003102', '02', '信号与系统', '', '3.5', '必修', '是', '58', '20250902', '补考'),
            ],
            table_attrs='class="displayTag striped"',
        )
        # 复刻学校不及格页两层外层布局表未闭合的真实特征
        html = f'<html><body><table><tr><td><table>{current_table}{past_table}</body></html>'
        with patch.object(self.query, '_request', return_value=_make_response(html)):
            failed = self.query.score_failed()

        self.assertEqual(failed['current'], [{
            '课程名': '信号与系统',
            '成绩': '52',
            '学分': '3.5',
            '考试时间': '20260620',
            'course_no': '003102',
            'course_seq': '03',
        }])
        self.assertEqual(failed['past'], [
            {
                '课程名': '信号与系统',
                '成绩': '48',
                '学分': '3.5',
                '考试时间': '20250618',
                'course_no': '003102',
                'course_seq': '01',
            },
            {
                '课程名': '信号与系统',
                '成绩': '58',
                '学分': '3.5',
                '考试时间': '20250902',
                'course_no': '003102',
                'course_seq': '02',
            },
        ])

    def test_resit_grades_align_both_6col_and_7col_headers_without_column_shift(self):
        # 7 列考试成绩表（首列为“序号”时旧逻辑会发生整行右移把课序号当成课程名）
        html_7col = _build_table(
            ('序号', '课程号', '课序号', '课程名', '学时', '学分', '考试成绩'),
            [('1', '080101', '01', '概率论与数理统计', '48', '3.0', '76')],
        )
        with patch.object(self.query, '_request', return_value=_make_response(html_7col)):
            res_7col = self.query.score_resit('2026-2027-1-1', 'ks01')

        self.assertEqual(res_7col, [{
            '课程名': '概率论与数理统计',
            '学分': '3.0',
            '成绩': '76',
            'course_no': '080101',
            'course_seq': '01',
        }])

    def test_compact_and_headerless_grade_tables_leave_missing_identity_empty_and_reject_truncation(self):
        compact = _build_table(
            ('课程名', '学分', '成绩'),
            [('马克思主义基本原理', '3', '89')],
            table_attrs='',
            use_thead=False,
        )
        with patch.object(self.query, '_request', return_value=_make_response(compact)):
            self.assertEqual(self.query.score_current_semester(), [{
                '课程名': '马克思主义基本原理',
                '学分': '3',
                '成绩': '89',
                'course_no': '',
                'course_seq': '',
            }])

        headerless = (
            '<table class="displayTag">'
            '<tr><td>1</td><td>c1</td><td>工程制图</td><td>必修</td><td>2.5</td><td>40</td><td>考试</td><td>82</td></tr>'
            '</table>'
        )
        with patch.object(self.query, '_request', return_value=_make_response(headerless)):
            self.assertEqual(self.query.score_current_semester(), [{
                '课程名': '工程制图',
                '学分': '2.5',
                '成绩': '82',
                'course_no': '',
                'course_seq': '',
            }])

        truncated_row = '<table><tr><th>课程号</th><th>课程名</th><th>学分</th><th>成绩</th></tr><tr><td>001</td><td>物理</td></tr></table>'
        with patch.object(self.query, '_request', return_value=_make_response(truncated_row)):
            with self.assertRaises(GradePageError) as ctx:
                self.query.score_current_semester()
        self.assertEqual(ctx.exception.page_type, 'incomplete_course_row')

    def test_weekly_schedule_parses_18col_rowspan_partial_span_trailing_col_and_same_name_classes(self):
        # 19 列（在标准 18 列末尾增加非合并“备注”列，检验续行不会因末尾列发生 tds[-7:] 错位）
        # 同时覆盖：
        # 1) 标准多时段 rowspan="2" 续行
        # 2) 仅“培养方案”跨两门课 rowspan="2"
        # 3) “课程号”与“课程名”跨两个同名教学班（课序号 01 / 02）rowspan="2"
        # 4) 前导零保留与教师末尾星号清理
        html = '''
        <table class="displayTag" id="user">
          <thead>
            <tr>
              <th class="sortable">培养方案</th>
              <th class="sortable">课程号</th>
              <th class="sortable">课程名</th>
              <th class="sortable">课序号</th>
              <th class="sortable">学分</th>
              <th class="sortable">课程属性</th>
              <th class="sortable">考试类型</th>
              <th class="sortable">教师</th>
              <th class="sortable">大纲日历</th>
              <th class="sortable">修读方式</th>
              <th class="sortable">选课状态</th>
              <th class="sortable">周次</th>
              <th class="sortable">星期</th>
              <th class="sortable">节次</th>
              <th class="sortable">节数</th>
              <th class="sortable">校区</th>
              <th class="sortable">教学楼</th>
              <th class="sortable">教室</th>
              <th class="sortable">备注</th>
            </tr>
          </thead>
          <tbody>
            <tr class="odd">
              <td rowspan="2">2024计算机方案</td>
              <td rowspan="2">008102</td>
              <td rowspan="2">操作系统</td>
              <td rowspan="2">01</td>
              <td rowspan="2">3.5</td>
              <td rowspan="2">必修</td>
              <td rowspan="2">考试</td>
              <td rowspan="2">张老师* </td>
              <td rowspan="2">查看</td>
              <td rowspan="2">正常</td>
              <td rowspan="2">置入</td>
              <td>1-2周</td><td>1</td><td>第一节</td><td>2</td><td>仙林校区</td><td>教2</td><td>201</td><td>理论</td>
            </tr>
            <tr class="odd">
              <td>1-2周</td><td>3</td><td>第三节</td><td>2</td><td>仙林校区</td><td>实C</td><td>501</td><td>上机</td>
            </tr>
            <tr class="even">
              <td rowspan="3">2024通识方案</td>
              <td>009001</td>
              <td>创新创业基础</td>
              <td>005</td>
              <td>2.0</td>
              <td>任选</td>
              <td>考查</td>
              <td>王老师</td>
              <td>查看</td>
              <td>正常</td>
              <td>选中</td>
              <td>2周</td><td>4</td><td>第五节</td><td>2</td><td>仙林校区</td><td>教1</td><td>105</td><td></td>
            </tr>
            <tr class="odd">
              <td rowspan="2">005011</td>
              <td rowspan="2">大学体育</td>
              <td>01</td>
              <td>1.0</td>
              <td>必修</td>
              <td>考查</td>
              <td>赵老师</td>
              <td>查看</td>
              <td>正常</td>
              <td>置入</td>
              <td>2周</td><td>2</td><td>第七节</td><td>2</td><td>仙林校区</td><td>体育馆</td><td>A1</td><td>一班</td>
            </tr>
            <tr class="even">
              <td>02</td>
              <td>1.0</td>
              <td>必修</td>
              <td>考查</td>
              <td>钱老师</td>
              <td>查看</td>
              <td>重修</td>
              <td>选中</td>
              <td>2周</td><td>5</td><td>第七节</td><td>2</td><td>仙林校区</td><td>体育馆</td><td>B2</td><td>二班</td>
            </tr>
          </tbody>
        </table>
        '''
        parsed = self.query._parse_weekly_schedule(BeautifulSoup(html, 'html.parser'))

        self.assertEqual(sorted(parsed.keys()), ['1', '2'])
        self.assertEqual(len(parsed['1']), 2)
        self.assertEqual(parsed['1'][0], {
            '课程号': '008102',
            'course_no': '008102',
            'course_seq': '01',
            '课程名': '操作系统',
            '学分': '3.5',
            '课程属性': '必修',
            '考试类型': '考试',
            '教师': '张老师',
            '修读方式': '正常',
            '选课状态': '置入',
            '星期': '1',
            '节次': '1',
            '节数': '2',
            '校区': '仙林校区',
            '教学楼': '教2',
            '教室': '201',
            '位置': '仙林校区教2201',
        })
        self.assertEqual(parsed['1'][1]['星期'], '3')
        self.assertEqual(parsed['1'][1]['节次'], '3')
        self.assertEqual(parsed['1'][1]['位置'], '仙林校区实C501')
        self.assertEqual(parsed['1'][1]['course_no'], '008102')
        self.assertEqual(parsed['1'][1]['course_seq'], '01')

        week2_identities = [
            (c['课程名'], c['课程号'], c['course_no'], c['course_seq'], c['教师'], c['星期'], c['教室'])
            for c in parsed['2']
        ]
        self.assertEqual(week2_identities, [
            ('操作系统', '008102', '008102', '01', '张老师', '1', '201'),
            ('操作系统', '008102', '008102', '01', '张老师', '3', '501'),
            ('创新创业基础', '009001', '009001', '005', '王老师', '4', '105'),
            ('大学体育', '005011', '005011', '01', '赵老师', '2', 'A1'),
            ('大学体育', '005011', '005011', '02', '钱老师', '5', 'B2'),
        ])

    def test_compact_schedule_keeps_empty_metadata_and_merged_rows(self):
        headers = ('课程名', '周次', '星期', '节次', '节数', '教室')
        table = _build_table(headers, [
            ('软件工程', '第1周', '2', '第一节', '2', ''),
            ('第2周', '4', '第三节', '2', '测试教室'),
        ]).replace('<td>软件工程', '<td rowspan="2">软件工程')
        html = '<table><tr><td>' + table + '</td></tr></table>'
        with patch.object(self.query, '_request', return_value=_make_response(html)):
            weekly = self.query.schedule_cx()
        self.assertEqual(weekly['1'][0]['教师'], '')
        self.assertEqual(weekly['1'][0]['教室'], '')
        self.assertEqual(weekly['2'][0]['课程名'], '软件工程')
        self.assertEqual(weekly['2'][0]['教室'], '测试教室')

    def test_missing_trailing_note_and_compact_continuation_keep_the_right_course(self):
        table = _build_table(('课程名', '周次', '星期', '节次', '节数', '备注'), [
            ('数学', '第1周', '1', '第一节', '2'),
            ('第2周', '3', '第三节', '1'),
        ])
        with patch.object(self.query, '_request', return_value=_make_response(table)):
            weekly = self.query.schedule_cx()
        self.assertEqual(weekly['2'][0]['课程名'], '数学')
        self.assertEqual(weekly['2'][0]['星期'], '3')

    def test_implicit_continuation_with_note_and_new_course_without_note_share_the_same_width(self):
        table = _build_table(('课程名', '周次', '星期', '节次', '节数', '校区', '教学楼', '教室', '备注'), [
            ('软件工程', '第1周', '2', '第一节', '2', '测试校区', '1号楼', '101', ''),
            ('第2周', '4', '第三节', '2', '测试校区', '1号楼', '102', '补课'),
            ('高等数学', '第2周', '5', '第五节', '2', '测试校区', '1号楼', '103'),
        ])
        with patch.object(self.query, '_request', return_value=_make_response(table)):
            weekly = self.query.schedule_cx()
        self.assertEqual([(c['课程名'], c['星期'], c['节次'], c['教室']) for c in weekly['2']],
                         [('软件工程', '4', '3', '102'), ('高等数学', '5', '5', '103')])

    def test_schedule_cx_and_history_detail_fallback_keep_missing_seq_empty_and_compatible_with_consumers(self):
        # 1) 无“课序号”列的精简课表：course_seq 为空串，且不改变 personal_schedule_service 的 series_id / event_id
        legacy_detail = _build_table(
            ('课程号', '课程名', '学分', '教师', '周次', '星期', '节次', '节数', '校区', '教学楼', '教室'),
            [('001009', '数据结构', '4', '李老师', '第1周', '2', '第一节', '2', '仙林校区', '教3', '302')],
        )
        baseline_schedule = {
            '1': [{
                '课程号': '001009',
                '课程名': '数据结构',
                '学分': '4',
                '课程属性': '',
                '考试类型': '',
                '教师': '李老师',
                '修读方式': '',
                '选课状态': '',
                '星期': '2',
                '节次': '1',
                '节数': '2',
                '校区': '仙林校区',
                '教学楼': '教3',
                '教室': '302',
                '位置': '仙林校区教3302',
            }],
        }
        periods = urp_service.get_schedule_period_times(self.query.account)
        baseline_event = identify_schedule(baseline_schedule, '2026-09-07', periods)['1'][0]

        self.query._request = lambda *_a, **_kw: SimpleNamespace(
            text=legacy_detail,
            content=legacy_detail.encode('utf-8'),
            encoding='utf-8',
        )
        saved = self.query.schedule_cx()
        self.assertEqual(saved['1'][0]['课程号'], '001009')
        self.assertEqual(saved['1'][0]['course_no'], '001009')
        self.assertEqual(saved['1'][0]['course_seq'], '')

        enriched_event = identify_schedule(saved, '2026-09-07', periods)['1'][0]
        self.assertEqual(enriched_event['series_id'], baseline_event['series_id'])
        self.assertEqual(enriched_event['event_id'], baseline_event['event_id'])
        self.assertEqual(enriched_event['course_no'], '001009')
        self.assertEqual(enriched_event['course_seq'], '')

        # 2) 当前课表为空、回退到同期的历年课表明细表时，同样保留 course_no 与 course_seq
        (self.temp_dir / 'schedule.json').write_text('{}', encoding='utf-8')
        empty_primary = _build_table(
            ('课程号', '课程名', '课序号', '周次', '星期', '节次', '节数', '校区', '教学楼', '教室'),
            [],
        )
        history_detail = (
            '<select name="zxjxjhh"><option value="2026-2027-1-1" selected>2026-2027学年秋</option></select>'
            + _build_table(
                ('课程号', '课程名', '课序号', '学分', '教师', '周次', '星期', '节次', '节数', '校区', '教学楼', '教室'),
                [('007003', '编译原理', '02', '3', '孙老师', '第3周', '5', '第三节', '2', '仙林校区', '教4', '401')],
            )
        )
        pages = iter([empty_primary, history_detail])
        self.query._request = lambda *_a, **_kw: SimpleNamespace(
            text=next(pages),
            content=b'',
            encoding='utf-8',
        )
        with patch('services.urp_service.get_config', return_value={'semester_start': '2026-09-07'}):
            fallback_schedule = self.query.schedule_cx()
        self.assertEqual(fallback_schedule['3'][0]['course_no'], '007003')
        self.assertEqual(fallback_schedule['3'][0]['course_seq'], '02')
        cached_disk = json.loads((self.temp_dir / 'schedule.json').read_text(encoding='utf-8'))
        self.assertEqual(cached_disk['3'][0]['course_no'], '007003')
        self.assertEqual(cached_disk['3'][0]['course_seq'], '02')

    def test_urp_service_grade_consumers_remain_compatible(self):
        sem = '2026-2027学年第一学期'
        overview_html = f'<a name="{sem}"></a>' + _build_table(
            ('课程号', '课序号', '课程名', '英文课程名', '学分', '课程属性', '成绩'),
            [('001001', '01', '高等数学', 'Calculus', '4.0', '必修', '95')],
        )
        failed_html = (
            _build_table(
                ('课程号', '课序号', '课程名', '学分', '成绩', '考试时间'),
                [('002002', '02', '大学物理', '3.0', '56', '20260615')],
            )
            + _build_table(
                ('课程号', '课序号', '课程名', '学分', '成绩', '考试时间'),
                [],
            )
        )
        current_html = _build_table(
            ('课程号', '课序号', '课程名', '学分', '成绩'),
            [('003003', '01', '程序设计', '3.5', '90')],
        )
        resit_html = _build_table(
            ('序号', '课程号', '课序号', '课程名', '学时', '学分', '考试成绩'),
            [('1', '002002', '02', '大学物理', '48', '3.0', '78')],
        )

        def fake_request(method, url, **kwargs):
            params = kwargs.get('params') or {}
            if 'bxqcjcxAction.do' in url:
                return _make_response(current_html, url=url)
            if 'cjSearchAction.do' in url:
                return _make_response(resit_html, url=url)
            if params.get('oper') == 'bjg':
                return _make_response(failed_html, url=url)
            return _make_response(overview_html, url=url)

        with patch('services.urp_service.get_current_urp_url', return_value='https://urp.example/'), \
             patch.object(URP_query, '_request', side_effect=fake_request):
            self.assertEqual(
                urp_service.get_current_semester_grades('2415108100'),
                [{'course': '程序设计', 'credit': '3.5', 'score': '90', 'course_no': '003003', 'course_seq': '01'}],
            )
            self.assertEqual(
                urp_service.get_grades_by_semester('2415108100', sem),
                [{'course': '高等数学', 'credit': '4.0', 'score': '95', 'course_no': '001001', 'course_seq': '01'}],
            )
            self.assertEqual(
                urp_service.get_latest_semester_grade_summary('2415108100'),
                {
                    'semester': sem,
                    'passed': [{'course': '高等数学', 'credit': '4.0', 'score': '95', 'course_no': '001001', 'course_seq': '01'}],
                    'failed': {
                        'current': [{'course': '大学物理', 'score': '56', 'credit': '3.0', 'exam_time': '20260615', 'course_no': '002002', 'course_seq': '02'}],
                        'past': [],
                    },
                },
            )
            self.assertEqual(
                urp_service.get_failed_grades('2415108100'),
                {
                    'current': [{'course': '大学物理', 'score': '56', 'credit': '3.0', 'exam_time': '20260615'}],
                    'past': [],
                },
            )
            self.assertEqual(
                urp_service.get_exam_scores('2415108100', '2026-2027-1-1', 'ks1'),
                [{'course': '大学物理', 'credit': '3.0', 'score': '78'}],
            )

    def test_overview_single_parse_reuse_and_repeated_headers_or_oversized_rowspan_self_heal(self):
        # 1) 成绩总览仅解析一次 HTML，同时返回补齐 course_no / course_seq 后的结果
        sem = '2026学年第一学期'
        source = object.__new__(URP_query)
        source._score_html = (
            f'<a name="{sem}"></a>'
            + _build_table(
                ('课程号', '课序号', '课程名', '学分', '成绩'),
                [
                    ('001010', '01', '离散数学', '3.0', '94'),
                    ('课程号', '课序号', '课程名', '学分', '成绩'),
                    ('001010', '02', '离散数学', '3.0', '89'),
                ],
            )
        )
        with patch('urp.query.BeautifulSoup', wraps=BeautifulSoup) as parse_spy:
            self.assertEqual(source.get_semesters(), [sem])
            self.assertEqual(source.score_by_semester(sem), [
                {'课程名': '离散数学', '学分': '3.0', '成绩': '94', 'course_no': '001010', 'course_seq': '01'},
                {'课程名': '离散数学', '学分': '3.0', '成绩': '89', 'course_no': '001010', 'course_seq': '02'},
            ])
            self.assertEqual(parse_spy.call_count, 1)

        # 2) 课表异常 rowspan="3"（实际仅 1 行就出现下一门完整课程行）自动复位 + 未标 rowspan 的 7 列续行对齐周次列
        schedule_html = '''
        <table class="displayTag">
          <thead>
            <tr>
              <th>课程号</th><th>课程名</th><th>课序号</th><th>学分</th><th>教师</th>
              <th>周次</th><th>星期</th><th>节次</th><th>节数</th><th>校区</th><th>教学楼</th><th>教室</th><th>备注</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td rowspan="3">004001</td><td rowspan="3">计算机网络</td><td rowspan="3">01</td>
              <td rowspan="3">3.0</td><td rowspan="3">周老师</td>
              <td>1周</td><td>1</td><td>第一节</td><td>2</td><td>仙林校区</td><td>教2</td><td>101</td><td>首行</td>
            </tr>
            <tr>
              <td>课程号</td><td>课程名</td><td>课序号</td><td>学分</td><td>教师</td>
              <td>周次</td><td>星期</td><td>节次</td><td>节数</td><td>校区</td><td>教学楼</td><td>教室</td><td>备注</td>
            </tr>
            <tr>
              <td>004002</td><td>软件工程</td><td>03</td><td>3.0</td><td>吴老师</td>
              <td>1周</td><td>2</td><td>第三节</td><td>2</td><td>仙林校区</td><td>教3</td><td>202</td><td>完整新行</td>
            </tr>
            <tr>
              <td>1周</td><td>4</td><td>第五节</td><td>2</td><td>仙林校区</td><td>实B</td><td>303</td>
            </tr>
          </tbody>
        </table>
        '''
        weekly = self.query._parse_weekly_schedule(BeautifulSoup(schedule_html, 'html.parser'))
        self.assertEqual(
            [(c['课程名'], c['course_no'], c['course_seq'], c['教师'], c['星期'], c['教室']) for c in weekly['1']],
            [
                ('计算机网络', '004001', '01', '周老师', '1', '101'),
                ('软件工程', '004002', '03', '吴老师', '2', '202'),
                ('软件工程', '004002', '03', '吴老师', '4', '303'),
            ],
        )


if __name__ == '__main__':
    unittest.main()
