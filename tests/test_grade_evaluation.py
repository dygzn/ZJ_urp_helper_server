"""成绩查询的评估限制回归。所有教务响应均在本地构造。"""
import unittest
from unittest.mock import patch

import requests
from flask import Flask

from routes.data_routes import data_bp
from routes.wechat_routes import wechat_bp
from services.urp_service import get_latest_makeup_grade_summary
from urp.query import GradeEvaluationRequiredError, GradePageError, URP_query


HAR_EVALUATION_HTML = (
    '<html><head><title>错误信息</title></head><body>'
    '<table class="error"><tr><td class="errorSpot"></td><td class="errorTop">'
    '<strong><font color="#990000">没有完成评估,不能查看成绩信息!</font></strong><br>'
    '</td></tr></table></body></html>'
)


def response(html):
    result = requests.Response()
    result.status_code = 200
    result.url = 'https://urp.example/gradeLnAllAction.do'
    result.encoding = 'utf-8'
    result._content = html.encode('utf-8')
    return result


class GradeEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('urp.query.load_user_cookies', return_value=({}, None)))
        self.query = URP_query('https://urp.example/', 'student')
        self.addCleanup(self.query.x.close)

    def test_unrecognized_200_pages_are_not_successful_empty_results(self):
        for html in ('', '<p>系统繁忙</p>', '<td class="errorTop">系统错误</td>',
                     '<input type="password"><table class="displayTag"></table>'):
            for method, args in (
                ('get_semesters', ()), ('score_by_semester', ('term',)),
                ('score_current_semester', ()), ('score_failed', ()), ('score_gpa', ()),
                ('get_exam_sessions', ()), ('score_resit', ('term', 'exam')),
            ):
                with self.subTest(html=html, method=method):
                    query = URP_query('https://urp.example/', 'student')
                    with query.x, patch.object(query, '_request', return_value=response(html)):
                        with self.assertRaises(GradePageError):
                            getattr(query, method)(*args)

    def test_explicit_empty_results_and_empty_controls_remain_valid(self):
        with patch.object(self.query, '_request', return_value=response('<p>暂无记录</p>')):
            self.assertEqual(self.query.get_semesters(), [])
            self.assertEqual(self.query.score_by_semester('term'), [])
            self.assertEqual(self.query.score_current_semester(), [])
            self.assertEqual(self.query.score_failed(), {'current': [], 'past': []})
            self.assertEqual(self.query.score_gpa()['学期绩点明细'], [])
            self.assertEqual(self.query.score_resit('term', 'exam'), [])
        with patch.object(self.query, '_request', return_value=response('<select name="jxzxjh"></select>')):
            self.assertEqual(self.query.get_exam_sessions(), {'semesters': [], 'exams': []})

    def test_zero_gpa_and_empty_gpa_details(self):
        with patch.object(self.query, '_request', return_value=response('<input style="width:60px" value="0">')):
            self.assertEqual(self.query.score_gpa()['学分绩点'], '0')
        header = '<tr><th>学年学期</th><th>学分绩点</th><th>学位绩点</th><th>加权学分学位绩点</th></tr>'
        with patch.object(self.query, '_request', return_value=response('<table class="displayTag">' + header + '</table>')):
            self.assertEqual(self.query.score_gpa()['学期绩点明细'], [])

    def test_incomplete_semester_cannot_use_a_later_empty_notice(self):
        first = '<a name="第一学期"></a>'
        for html in (first, first + '<a name="第二学期"></a>暂无记录',
                     first + '<table class="displayTag" id="user"><tr><td>部分内容'):
            with self.subTest(html=html), patch.object(self.query, '_fetch_score_html', return_value=html):
                with self.assertRaises(GradePageError):
                    self.query.get_semesters()

    def test_unrelated_tables_and_truncated_grade_controls_are_rejected(self):
        unrelated = '<table class="displayTag"><tr><td>其他栏目</td></tr></table>'
        for method, args, html in (
            ('score_failed', (), unrelated),
            ('score_current_semester', (), unrelated),
            ('score_resit', ('term', 'exam'), unrelated),
            ('score_gpa', (), '<input style="width:60px" value="3"><table>'),
            ('get_exam_sessions', (), '<select name="jxzxjh">'),
            ('get_exam_sessions', (), '<select name="jxzxjh"><option value="x">学期</option></select>'),
            ('score_current_semester', (), '<table><tr><th>课程名</th><th>学分</th><th>成绩</th></tr>'),
        ):
            with self.subTest(method=method, html=html), patch.object(self.query, '_request', return_value=response(html)):
                with self.assertRaises(GradePageError):
                    getattr(self.query, method)(*args)

    def test_compact_table_with_scores_is_not_a_successful_empty_result(self):
        header = '<table><tr><th>课程名</th><th>学分</th><th>成绩</th></tr>'
        row = '<tr><td>物理</td><td>3</td><td>0</td></tr>'
        with patch.object(self.query, '_request', return_value=response(header + row + '</table>')) as req:
            self.assertEqual(
                self.query.score_current_semester(),
                [{'课程名': '物理', '学分': '3', '成绩': '0', 'course_no': '', 'course_seq': ''}],
            )
            req.assert_called_once()
        header_with_id = '<table><tr><th>课程号</th><th>课序号</th><th>课程名</th><th>学分</th><th>成绩</th></tr>'
        row_with_id = '<tr><td>00102</td><td>01</td><td>物理</td><td>3</td><td>0</td></tr>'
        with patch.object(self.query, '_request', return_value=response(header_with_id + row_with_id + '</table>')) as req:
            self.assertEqual(
                self.query.score_current_semester(),
                [{'课程名': '物理', '学分': '3', '成绩': '0', 'course_no': '00102', 'course_seq': '01'}],
            )
            req.assert_called_once()
        with patch.object(self.query, '_request', return_value=response(header + '<tr><td>物理</td></tr></table>')) as req:
            with self.assertRaises(GradePageError) as ctx:
                self.query.score_current_semester()
            self.assertEqual(ctx.exception.page_type, 'incomplete_course_row')
            req.assert_called_once()

    def test_empty_table_with_course_headers_remains_valid(self):
        html = '<table class="displayTag"><tr><th>课程名</th><th>学分</th><th>考试成绩</th></tr></table>'
        with patch.object(self.query, '_request', return_value=response(html)):
            self.assertEqual(self.query.score_failed(), {'current': [], 'past': []})
            self.assertEqual(self.query.score_current_semester(), [])
            self.assertEqual(self.query.score_resit('term', 'exam'), [])

    def test_evaluation_notice_is_not_an_empty_grade_result(self):
        notice = '<td class="errorTop"><strong><font>没有完成评估,不能查看成绩信息!</font></strong><br></td>'
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        client = app.test_client()
        with patch('requests.sessions.Session.request', return_value=response(notice)) as transport, \
             patch('auth.get_user_by_device', return_value={'username': 'student', 'password': 'test-only'}), \
             patch('auth.get_config', return_value={'grades_require_member': False}), \
             patch('auth.check_login_status', return_value=(True, {})), \
             patch('services.urp_service.get_current_urp_url', return_value='https://urp.example/'):
            for path in ('latest_summary', 'failed', 'semesters', 'by_semester?semester=term',
                         'current', 'gpa', 'exam_sessions', 'exam_scores?jxzxjh=term&ksbh=exam', 'latest_makeup'):
                with self.subTest(path=path):
                    transport.reset_mock()
                    result = client.get('/api/grades/' + path, headers={'X-Device-ID': 'offline-device'}).get_json()
                    self.assertFalse(result['success'])
                    self.assertEqual(result['code'], 'EVALUATION_REQUIRED')
                    self.assertIn('教学评估尚未完成', result['message'])
                    self.assertIn('重新查询', result['message'])
                    transport.assert_called_once()

    def test_gbk_evaluation_notice_with_full_width_punctuation(self):
        result = response('')
        result.encoding = 'ISO-8859-1'
        result._content = '<td class="errorTop">没有完成评估，<br> 不能查看成绩信息！</td>'.encode('gbk')
        with patch.object(self.query, '_request', return_value=result):
            with self.assertRaisesRegex(GradeEvaluationRequiredError, '教学评估尚未完成'):
                self.query.score_gpa()

    def test_har_gbk_error_page_and_wording_variants_raise_evaluation_required(self):
        variants = (
            HAR_EVALUATION_HTML,
            '<td class="errorTop">未进行评估，不能查看成绩！</td>',
            '<td class="errorTop">没有完成评教，无法查询成绩信息</td>',
            '<td class="errorTop">请先完成教学评估，再查看成绩</td>',
        )
        for html in variants:
            with self.subTest(html=html):
                raw = response('')
                raw.encoding = 'GBK'
                raw._content = html.encode('gbk')
                with patch.object(self.query, '_request', return_value=raw):
                    with self.assertRaises(GradeEvaluationRequiredError):
                        self.query.score_failed()

    def test_latest_makeup_short_circuits_on_first_evaluation_blocked_session(self):
        sessions = {
            'semesters': [],
            'exams': [
                {'jxzxjh': '2026-2027-1-1', 'ksbh': 'a', 'name': '2026秋学期补考-仙林'},
                {'jxzxjh': '2026-2027-1-1', 'ksbh': 'b', 'name': '2026秋学期补考-高淳'},
                {'jxzxjh': '2025-2026-2-1', 'ksbh': 'c', 'name': '2026春学期补考'},
            ],
        }
        with patch('services.urp_service.get_current_urp_url', return_value='https://urp.example/'), \
             patch('urp.URP_query') as query_cls:
            instance = query_cls.return_value
            instance.get_exam_sessions.return_value = sessions
            instance.score_resit.side_effect = GradeEvaluationRequiredError()
            with self.assertRaises(GradeEvaluationRequiredError):
                get_latest_makeup_grade_summary('student')
            self.assertEqual(instance.score_resit.call_count, 1)

    def test_latest_makeup_keeps_published_rows_and_stops_further_periods_when_partially_blocked(self):
        sessions = {
            'semesters': [],
            'exams': [
                {'jxzxjh': '2026-2027-1-1', 'ksbh': 'a', 'name': '2026秋学期补考-仙林'},
                {'jxzxjh': '2026-2027-1-1', 'ksbh': 'b', 'name': '2026秋学期补考-高淳'},
                {'jxzxjh': '2025-2026-2-1', 'ksbh': 'c', 'name': '2026春学期补考'},
            ],
        }
        with patch('services.urp_service.get_current_urp_url', return_value='https://urp.example/'), \
             patch('urp.URP_query') as query_cls:
            instance = query_cls.return_value
            instance.get_exam_sessions.return_value = sessions
            instance.score_resit.side_effect = [
                [{'课程名': '高等数学', '学分': '4', '成绩': '75'}],
                GradeEvaluationRequiredError(),
            ]
            summary = get_latest_makeup_grade_summary('student')
            self.assertEqual(instance.score_resit.call_count, 2)
            self.assertEqual(summary['latest_published']['results'][0]['course'], '高等数学')
            self.assertEqual(summary['errors'][0]['code'], 'EVALUATION_REQUIRED')

    def test_unrelated_current_semester_error_keeps_its_own_message(self):
        with patch.object(self.query, '_request', return_value=response('<td class="errorTop">查询未开放</td>')):
            with self.assertRaisesRegex(Exception, '本学期成绩查询未打开'):
                self.query.score_current_semester()

    def test_empty_grades_and_evaluation_course_titles_are_not_blocked(self):
        html = '<table class="displayTag"><caption>教学评估方法</caption><tr><th>课程名称</th><th>学分</th><th>成绩</th></tr></table>'
        with patch.object(self.query, '_request', return_value=response(html)):
            self.assertEqual(self.query.score_failed(), {'current': [], 'past': []})

    def test_wechat_returns_the_evaluation_notice_instead_of_an_upstream_error(self):
        app = Flask(__name__)
        app.register_blueprint(wechat_bp)
        client = app.test_client()
        with (patch('auth.get_wechat_request_session', return_value={'openid': 'test'}),
              patch('services.wechat_access.get_account', return_value={'username': 'student', 'password': 'test'}),
              patch('services.wechat_access.config_service.get_config', return_value={'grades_require_member': False}),
              patch('services.wechat_access.urp_service.check_login_status', return_value=(True, {})),
              patch.object(URP_query, 'get_semesters', side_effect=GradeEvaluationRequiredError),
              patch('services.urp_service.get_current_urp_url', return_value='https://urp.example/')):
            for path in ('/api/wechat/grades/latest_summary', '/api/wechat/semesters'):
                result = client.get(path)
                self.assertEqual(result.status_code, 409)
                self.assertEqual(result.get_json()['code'], 'EVALUATION_REQUIRED')
                self.assertIn('教学评估尚未完成', result.get_json()['message'])
