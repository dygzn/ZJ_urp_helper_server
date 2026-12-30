"""真实 HTML 解析和 Requests 重定向逻辑，只使用离线教务响应。"""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import requests
from flask import Flask
from routes.data_routes import data_bp
from urp import URP_query
from urp.course_selection import (
    drop_selected_course, fetch_course_selection_overview, fetch_selected_courses, parse_selected_courses_page,
    submit_course_selection,
)
from urp.login import URPSessionExpiredError

if __package__:
    from .test_urp_requests import OfflineAdapter
else:
    from test_urp_requests import OfflineAdapter


URL = 'http://offline.test/'
SHELL = '<iframe name="inforUpContent" src="xkAction.do?actionType=2"></iframe>'
MAINTENANCE = '<table id="user"><tr><td>系统正在维护</td></tr></table>'
COURSE_LIST = """
<form name="xkActionForm" action="xkAction.do" method="post">
<input type="hidden" name="actionType" value="9">
<table id="user"><thead><tr><th>选择</th><th>课程号</th><th>课程名称</th></tr></thead>
<tr><td><input type="checkbox" name="kcId" value="AA_01"></td><td>AA</td><td>模拟课</td></tr>
</table></form>
"""
HEADER = '<thead><tr><th>操作</th><th>课程号</th><th>课程名</th><th>课序号</th></tr></thead>'
ROW = '<tr><td><a href="xkAction.do?actionType=10&amp;kcId=AA_01">退</a></td><td>AA</td><td>模拟课</td><td>01</td></tr>'
EMPTY = '<table id="user">' + HEADER + '</table>'
BEFORE = EMPTY.replace('</table>', ROW + '</table>')


class CourseResults(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('urp.query.load_user_cookies', return_value=({}, '')))
        self.enterContext(patch('services.urp_transport.get_urp_routing', return_value={'transport': 'zerotier'}))
        self.enterContext(patch('urp.query.get_urp_routing', return_value={'transport': 'zerotier'}))

    def fixture(self, *items):
        query = URP_query(URL, 'demo')
        adapter = OfflineAdapter([item if isinstance(item, tuple) else (200, item, None) for item in items])
        query.x.mount('http://', adapter)
        self.addCleanup(query.x.close)
        return query, adapter.calls

    def test_an_unrecognized_iframe_is_not_a_selection_page(self):
        for content in (MAINTENANCE, '<h2>维护中</h2>', '<form name="xkActionForm"></form>'):
            with self.subTest(content=content):
                query, _ = self.fixture(SHELL, content)
                self.assertFalse(fetch_course_selection_overview(query)['available'])
                query, sent = self.fixture(SHELL, content, '<input id="msg" value="选课成功">')
                result = submit_course_selection(query, ['AA_01'])
                self.assertFalse(result['selected_ok'])
                self.assertEqual([r.method for r in sent], ['GET','GET'])

    def test_readable_table_without_submit_form_cannot_be_used_to_write(self):
        query, sent = self.fixture(EMPTY, '<input id="msg" value="选课成功">')
        result = submit_course_selection(query, ['AA_01'])
        self.assertFalse(result['selected_ok'])
        self.assertEqual(len(sent), 1)

    def test_success_marker_must_be_explicit_and_uncontested(self):
        for message, expected in [('选课成功！', True), ('未选课成功', False), ('没有选课成功', False),
                                  ('选课成功！另一门选课失败', False), ('如果选课成功请查看已选', False),
                                  ('选课成功？', False), ('', False)]:
            with self.subTest(message=message):
                query, sent = self.fixture(COURSE_LIST, f'<input id="msg" value="{message}">')
                self.assertIs(submit_course_selection(query, ['AA_01'])['selected_ok'], expected)
                self.assertEqual(len(sent), 2)

    def test_invalid_or_incomplete_table_never_confirms_drop(self):
        for response in (MAINTENANCE, COURSE_LIST, BEFORE,
                         EMPTY.replace('</table>', '<tr><td colspan="4">维护中</td></tr></table>'),
                         EMPTY.replace('</table>', '<tr><td></td><td>AA</td></tr></table>'),
                         EMPTY.replace('</table>', ROW.replace('>01<','><')+'</table>'),
                         '<input id="msg" value="未退课成功">'+EMPTY,
                         '<div class="error">服务器维护中</div>'+EMPTY):
            with self.subTest(response=response):
                query, sent = self.fixture(BEFORE, response)
                result = drop_selected_course(query, course_id='AA')
                self.assertFalse(result['dropped_ok'])
                self.assertEqual(len(sent), 2)

    def test_multiple_groups_require_distinct_readable_titles(self):
        main = '<table id="tblHead"><tr><td><b>选中课程</b></td></tr></table>' + EMPTY
        for heading in ('', '志愿课程', '<b>选中课程</b>'):
            with self.subTest(heading=heading):
                page = main + f'<table id="tblHead"><tr><td>{heading}</td></tr></table>' + BEFORE
                self.assertFalse(parse_selected_courses_page(page)['verified'])

    def test_last_course_can_be_removed_and_valid_empty_table_is_verified(self):
        self.assertTrue(parse_selected_courses_page(EMPTY)['verified'])
        query, _ = self.fixture(BEFORE, EMPTY)
        result = drop_selected_course(query, course_id='AA')
        self.assertTrue(result['dropped_ok'])
        self.assertEqual(result['selected']['total_count'], 0)

    def test_redirect_never_repeats_submit_or_drop_even_on_same_origin(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                query, sent = self.fixture(COURSE_LIST, (status, '', URL+'xkAction.do'),
                                            '<input id="msg" value="选课成功">')
                result = submit_course_selection(query, ['AA_01'])
                self.assertFalse(result['selected_ok'])
                self.assertTrue(result['needs_verification'])
                self.assertEqual(len(sent), 2)
                query, sent = self.fixture(BEFORE, (status, '', URL+'xkAction.do?actionType=10&kcId=AA_01'), EMPTY)
                result = drop_selected_course(query, course_id='AA')
                self.assertFalse(result['dropped_ok'])
                self.assertTrue(result['needs_verification'])
                self.assertEqual(len(sent), 2)

    def test_stale_or_damaged_submit_form_cannot_write(self):
        for page in (COURSE_LIST.replace('name="kcId"', 'disabled name="kcId"'),
                     COURSE_LIST.replace('AA_01','AA_02'), COURSE_LIST.split('</table>')[0],
                     COURSE_LIST.replace('name="kcId"', 'name="unused"'),
                     '<p>系统正在维护</p>'+COURSE_LIST,
                     COURSE_LIST.replace('value="9"', 'value="10"')):
            with self.subTest(page=page):
                query, calls = self.fixture(SHELL, page, '<input id="msg" value="选课成功">')
                self.assertFalse(submit_course_selection(query, ['AA_01'])['selected_ok'])
                self.assertEqual(len(calls), 2)

    def test_verification_requires_complete_main_table_without_errors(self):
        for page in ('<table id="tblHead"><tr><td><b>志愿课程</b></td></tr></table>'+EMPTY,
                     '<table id="tblHead"></table>'+EMPTY.replace('</table>', ''),
                     '<p>教务系统正在维护</p>'+EMPTY, '<p>退课失败</p>'+EMPTY,
                     '<p>保存失败</p>'+EMPTY, '<p>本次操作未保存</p>'+EMPTY,
                     '<script>alert("退课失败")</script>'+EMPTY):
            with self.subTest(page=page):
                self.assertFalse(parse_selected_courses_page(page)['verified'])
                query, _ = self.fixture(BEFORE, page)
                self.assertFalse(drop_selected_course(query, course_id='AA')['dropped_ok'])

    def test_ambiguous_or_conflicting_receipts_require_verification(self):
        for page in ('<script>//xs("选课成功！")</script>',
                     '<script>function later(){xs("选课成功！");}</script>',
                     '<input id="msg" value="选课成功"><p>选课失败</p>',
                     '<input id="msg" value="选课成功"><p>提交失败，请重试</p>',
                     '<input id="msg" value="选课成功"><form><table>',
                     '<script>xs("选课成功！");alert("选课失败");</script>',
                     '<input id="msg" value="数据库连接异常">',
                     '<input id="msg" value="教务系统内部错误">'):
            with self.subTest(page=page):
                query, _ = self.fixture(COURSE_LIST, page)
                result = submit_course_selection(query, ['AA_01'])
                self.assertFalse(result['selected_ok'])
                self.assertTrue(result['needs_verification'])

    def test_partial_response_or_redirect_is_not_a_verified_read(self):
        for status in (206, 302):
            with self.subTest(status=status):
                query, _ = self.fixture((status, EMPTY, None))
                with self.assertRaises(ValueError):
                    fetch_selected_courses(query)
                query, calls = self.fixture((status, COURSE_LIST, None), '<input id="msg" value="选课成功">')
                with self.assertRaises(ValueError):
                    submit_course_selection(query, ['AA_01'])
                self.assertEqual(len(calls), 1)

    def test_same_course_changed_section_is_not_dropped(self):
        href = 'xkAction.do?actionType=10&kcId=AA'
        page = BEFORE.replace('AA_01','AA').replace('>01<','>02<')
        query, sent = self.fixture(page, EMPTY)
        with self.assertRaises(ValueError):
            drop_selected_course(query, drop_href=href, course_id='AA', course_seq='01')
        self.assertEqual(len(sent), 1)

    def test_submit_rebuilds_the_filtered_page_not_default_selection(self):
        filters = """<form name="xkActionFormB" action="xkAction.do" method="post">
          <input name="kch" type="text" value=""><input type="hidden" name="actionType" value="2"></form>"""
        pager = """<form name="xkActionFormA"><input name="pageNumber1">
          <input type="hidden" name="actionType" value="2"></form>"""
        query, sent = self.fixture(filters, COURSE_LIST.replace('AA_01','BB_02')+pager, COURSE_LIST,
                                   '<input id="msg" value="选课成功！">')
        result = submit_course_selection(query, ['AA_01'], form_values={'kch':'AA'}, page=2)
        self.assertTrue(result['selected_ok'])
        self.assertEqual(len(sent), 4)
        self.assertIn(b'kch=AA', sent[1].body)
        self.assertIn(b'pageNumber1=2', sent[2].body)
        self.assertIn(b'kcId=AA_01', sent[3].body)


class WebCourseSession(unittest.TestCase):
    """真实路由及 SQLite 绑定，教务层只使用离线 HTML。"""

    def setUp(self):
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(data_bp)
        self.user = {'username':'demo', 'bind_time':'initial', 'device_id':'phone', 'password':''}
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE users(device_id TEXT PRIMARY KEY, username TEXT, bind_time TEXT);
            INSERT INTO users VALUES('phone','demo','initial');
            CREATE TABLE temporary_sessions(device_id TEXT PRIMARY KEY, username TEXT, session_id TEXT, expires_at INTEGER);
        """)
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        for name, value in [('auth.get_user_by_device', self.user), ('auth._check_member_access', (True,None)),
                            ('routes.data_routes.get_current_urp_url', URL), ('auth.get_current_urp_url', URL),
                            ('services.urp_service.get_current_urp_url', URL),
                            ('services.course_write_guard.get_db', self.db), ('auth.invalidate_login_cache',None),
                            ('services.urp_service.user_cookie_version','cookie-v1'),
                            ('urp.query.load_user_cookies', ({},'')),
                            ('services.urp_transport.get_urp_routing', {'transport':'zerotier'}),
                            ('urp.query.get_urp_routing', {'transport':'zerotier'})]:
            self.enterContext(patch(name, return_value=value))
        self.enterContext(patch('services.course_write_guard.STATE_DIR', Path(tmp)))
        self.login = self.enterContext(patch('auth.check_login_status', return_value=(True,{})))
        self.query = URP_query(URL,'demo')
        self.addCleanup(self.query.x.close)
        self.enterContext(patch('urp.URP_query', return_value=self.query))

    def request(self, action='submit', key='first', account='demo', **payload):
        headers = {'X-Device-ID':'phone','X-Academic-Account':account}
        path = '/api/course_selection/'+action
        client = self.app.test_client()
        if action in ('selected','overview'):
            return client.get(path,headers=headers)
        return client.post(path,headers=headers,json=dict(kc_ids=['AA_01'],request_id=key,**payload))

    def test_relogin_is_inside_account_lock(self):
        replies = []
        def login(*args, **kw):
            if self.login.call_count == 2:
                with ThreadPoolExecutor(1) as pool:
                    for action in ('submit','overview','filter','selected'):
                        response = pool.submit(self.request, action, 'other').result(timeout=3)
                        replies.append(response.status_code)
            return True, {}
        self.login.side_effect = login
        with patch.object(self.query,'course_selection_submit',
                          side_effect=[URPSessionExpiredError(),{'selected_ok':True}]) as operation:
            self.assertTrue(self.request().json['selected_ok'])
            self.assertEqual(replies, [409]*4)
            self.assertEqual(operation.call_count, 2)
            self.assertEqual(self.login.call_count, 2)

    def test_stale_account_is_rejected_before_login_or_access(self):
        for action in ('submit','drop','selected','overview','filter'):
            for account in ('other',''):
                self.assertEqual(self.request(action,account=account).status_code,409)
        self.login.assert_not_called()

    def test_binding_replaced_after_preparation_never_writes(self):
        for action, html in [('submit',COURSE_LIST),('drop',BEFORE)]:
            with self.subTest(action=action):
                self.db.execute("UPDATE users SET bind_time='initial'")
                def prepare(*args, **kw):
                    self.db.execute("UPDATE users SET bind_time='changed'")
                    return type('Page',(),{'text':html,'status_code':200})()
                with patch.object(self.query,'_request',side_effect=prepare) as request:
                    result = self.request(action,course_id='AA',course_seq='01')
                    self.assertFalse(result.json['success'])
                    self.assertIn('切换', result.json['message'])
                    request.assert_called_once()

    def test_connection_loss_requires_real_verified_read_before_new_id(self):
        with patch.object(self.query,'course_selection_submit',side_effect=requests.ConnectionError()) as submit:
            response = self.request()
            self.assertTrue(response.json['needs_verification'])
            self.assertIn('核对',response.json['message'])
            self.assertEqual(self.request(key='second').status_code,409)
            submit.assert_called_once()
        adapter = OfflineAdapter([(200, MAINTENANCE, None), (200, EMPTY, None),
                                  (200, COURSE_LIST, None), (200, '<input id="msg" value="选课成功">', None)])
        self.query.x.mount('http://',adapter)
        self.assertFalse(self.request('selected').json['success'])
        self.assertEqual(self.request(key='third').status_code,409)
        self.assertTrue(self.request('selected').json['success'])
        self.assertTrue(self.request(key='fourth').json['selected_ok'])
        self.assertEqual([r.method for r in adapter.calls], ['GET','GET','GET','POST'])

    def test_drop_timeout_requires_original_group_on_refresh(self):
        self._check_drop_group('志愿课程', '待抽签课程', timeout=True)

    def test_incomplete_drop_receipt_requires_original_group_on_refresh(self):
        self._check_drop_group('待抽签课程', '志愿课程', timeout=False)

    def _check_drop_group(self, target, other, *, timeout):
        def heading(name):
            return f'<table id="tblHead"><tr><td><b>{name}</b></td></tr></table>'

        main = heading('选中课程') + EMPTY
        before = main + heading(target) + BEFORE
        complete = main + heading(target) + EMPTY
        # 主表有效、另一个分组有效、目标标题存在但缺表，都不能解除待核对状态。
        partial = [main, main + heading(other) + EMPTY,
                   main + heading(target) + heading(other) + EMPTY]
        pages = [before] + ([] if timeout else [main]) + partial + [complete, COURSE_LIST,
                 '<input id="msg" value="选课成功">']
        adapter = OfflineAdapter([(200, page, None) for page in pages])
        self.query.x.mount('http://', adapter)
        send = adapter.send

        def dispatch(request, **kwargs):
            if timeout and 'actionType=10' in request.url:
                raise requests.Timeout()
            return send(request, **kwargs)

        with patch.object(adapter, 'send', side_effect=dispatch) as sent:
            response = self.request('drop', course_id='AA', course_seq='01')
            self.assertTrue(response.json['needs_verification'])
            for index in range(len(partial)):
                refresh = self.request('selected')
                self.assertFalse(refresh.json['success'], index)
                self.assertEqual(self.request('drop', key='retry', course_id='AA').status_code, 409)
                self.assertEqual(self.request(key='other').status_code, 409)
            self.assertTrue(self.request('selected').json['success'])
            self.assertEqual(self.request('drop', course_id='AA', course_seq='01').status_code, 409)
            self.assertTrue(self.request(key='fresh').json['selected_ok'])
            self.assertEqual(sum('actionType=10' in call.args[0].url for call in sent.call_args_list), 1)

    def test_decoding_error_after_dispatch_does_not_reopen_writes(self):
        for operation, page in [('submit', COURSE_LIST), ('drop', BEFORE)]:
            with self.subTest(operation=operation):
                adapter = OfflineAdapter([(200, page, None), (200, EMPTY, None)])
                self.query.x.mount('http://',adapter)
                send = adapter.send
                def with_broken_receipt(request, **kwargs):
                    if request.method == 'POST' or 'actionType=10' in request.url:
                        raise UnicodeDecodeError('utf8', b'x', 0, 1, 'invalid response')
                    return send(request, **kwargs)

                with patch.object(adapter, 'send', side_effect=with_broken_receipt):
                    response = self.request(operation, key=operation, course_id='AA', course_seq='01')
                    self.assertTrue(response.json['needs_verification'])
                self.assertEqual(self.request(key='later').status_code, 409)
                self.assertTrue(self.request('selected').json['success'])
