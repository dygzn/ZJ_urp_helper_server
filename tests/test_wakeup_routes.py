"""隔离数据库与教务缓存，覆盖无设备凭证的 WebView 和原设备导出入口。"""
import csv
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from flask import Flask
from database import get_db, init_db, init_database_connections
from routes.wakeup_routes import wakeup_bp
from services import temporary_session_service as sessions

ROOT = Path(__file__).resolve().parents[1]
LINK = '/api/schedule/wakeup/link'
FILE = '/api/schedule/wakeup.csv'
READ = '/wakeup/xkAction.do?actionType=6'
AUTH = {'X-Device-ID': 'browser-only', 'X-Export-Account': 'student-a'}
EXAMS = {**AUTH, 'X-WakeUp-Scope': 'exams'}
ALL = {**AUTH, 'X-WakeUp-Scope': 'all'}
FINAL = {'考试名': '期末', '课程': '计算机网络', '考试星期': '5', '考试时间': '08:30-10:00',
         '考试周次': '17', '位置': '逸夫楼402', '座位号': '07', '准考证号': 'sensitive-field'}
MATH = {'课程名': '高等数学', '教师': '林老师', '位置': 'A203', '星期': 2, '节次': 3,
        '节数': 2, '课程号': 'internal-number', 'event_id': 'private-event'}
ENGLISH = {'课程名': '英语 <测验> & 听力', '星期': 7, '节次': 10, '节数': 1}


class WakeupRoutesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = {'semester_start': '2026-09-07', 'database': {
            'type': 'sqlite', 'sqlite_path': str(self.root / 'test.db')}}
        for target in ('database.get_config', 'routes.wakeup_routes.get_config',
                       'services.urp_service.get_config'):
            self.enterContext(patch(target, return_value=self.config))
        self.enterContext(patch.object(sessions, 'TEMPORARY_DATA_ROOT', str(self.root / 'temporary')))
        self.enterContext(patch('auth.check_login_status', side_effect=AssertionError('unexpected URP login')))
        self.enterContext(patch('requests.sessions.Session.request', side_effect=AssertionError('network')))
        self.enterContext(patch('services.urp_service.user_data_file', side_effect=self.cache_path))
        init_db()
        with get_db() as conn:
            for device, username in [('browser-only', 'student-a'), ('second', 'student-b')]:
                conn.execute('INSERT INTO user_account VALUES (?, ?, ?, ?, ?)',
                             (username, '', '2026-09-01', '2026-09-01', '2026-09-01'))
                conn.execute('INSERT INTO users (device_id,username,password,bind_time) VALUES (?,?,?,?)',
                             (device, username, '', '2026-09-01'))
        self.app = Flask(__name__, template_folder=str(ROOT / 'templates'), static_folder=str(ROOT / 'static'))
        init_database_connections(self.app)
        self.app.testing = True
        self.app.jinja_env.globals['static_versioned'] = lambda name: '/static/' + name
        self.app.register_blueprint(wakeup_bp)
        self.client = self.app.test_client()
        self.cache = self.root / 'student-a' / 'schedule.json'
        self.exams = self.cache.with_name('exams.json')
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({1: [MATH, ENGLISH], 3: [MATH], 5: [MATH], 9: [MATH]}))

    def cache_path(self, username, filename):
        self.assertIn(filename, ('schedule.json', 'exams.json'))
        if sessions.current_temporary_session(username):
            return sessions.user_data_file(username, filename)
        return str(self.root / username / filename)

    def issue(self, headers=AUTH):
        response = self.client.post(LINK, headers=headers)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.json['data']
        self.assertRegex(data['path'], r'^/wakeup#[A-Za-z0-9_-]{43}$')
        self.assertTrue(response.cache_control.no_store)
        return data['path'].split('#')[1]

    def test_binding_account_and_current_term_required(self):
        for endpoint, method in ((LINK, self.client.post), (FILE, self.client.get)):
            self.assertEqual(method(endpoint).status_code, 401)
            self.assertEqual(method(endpoint, headers={**AUTH, 'X-Export-Account': 'student-b'}).status_code, 409)
        self.config['semester_cache_reset_at_ns'] = time.time_ns() + 10**10
        self.assertEqual(self.client.post(LINK, headers=AUTH).status_code, 409)
        self.assertEqual(self.client.get(FILE, headers=AUTH).status_code, 409)
        self.config.pop('semester_cache_reset_at_ns')
        self.cache.write_text('{}')
        self.assertEqual(self.client.post(LINK, headers=AUTH).status_code, 409)

    def test_csv_download_and_parser_contract(self):
        response = self.client.get(FILE, headers=AUTH)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertTrue(response.cache_control.no_store)
        self.assertIn('attachment', response.headers['Content-Disposition'])
        self.assertEqual(list(csv.reader(io.StringIO(response.get_data(as_text=True))))[1:],
                         [['高等数学', '2', '3', '4', '林老师', 'A203', '1-5单、9'],
                          ['英语 <测验> & 听力', '7', '10', '10', '无', '无', '1']])
        token = self.issue()
        with get_db() as conn:
            row = conn.execute('SELECT * FROM wakeup_links').fetchone()
            self.assertEqual(row['token_hash'], hashlib.sha256(token.encode()).hexdigest())
            self.assertNotIn(token, str(dict(row)))
        visitor = self.app.test_client()
        for path in ('/wakeup', '/wakeup?ticket=' + token):
            landing = visitor.get(path)
            self.assertNotIn('高等数学', landing.text)
            self.assertNotIn(token, landing.text)
            self.assertIn(READ, landing.text)
        self.assertEqual(visitor.get(READ).status_code, 405)
        self.assertEqual(visitor.post(READ + '&ticket=' + token, data={'ticket': 'bad'}).status_code, 410)
        display = visitor.post(READ, data={'ticket': token})
        self.assertEqual(display.status_code, 200)
        self.assertTrue(display.cache_control.no_store)
        self.assertEqual(display.headers['Referrer-Policy'], 'no-referrer')
        self.assertIn("frame-ancestors 'none'", display.headers['Content-Security-Policy'])
        for hidden in (token, 'student-a', 'browser-only', 'internal-number', 'private-event', '<测验>'):
            self.assertNotIn(hidden, display.text)
        table = BeautifulSoup(display.data, 'html.parser').find('table', attrs={'class': 'displayTag'})
        headers = [th.get_text(strip=True) for th in table.thead.find_all('th')]
        records = [dict(zip(headers, [td.get_text(strip=True) for td in tr.find_all('td')], strict=True))
                   for tr in table.tbody.find_all('tr')]
        self.assertEqual(records[0], {'课程名': '高等数学', '教师': '林老师', '教学楼': '',
                                      '教室': 'A203', '星期': '2', '节次': '3', '节数': '2', '周次': '1,3,5,9周'})
        self.assertEqual(records[1]['课程名'], ENGLISH['课程名'])
        self.assertEqual(visitor.post(READ, data={'ticket': token}).status_code, 410)

    def test_exam_scope_csv_and_one_time_web_have_matching_data(self):
        self.exams.write_text(json.dumps({'17': [FINAL, {**FINAL, '考试时间': '待定'}]}))
        for headers, courses in ((EXAMS, 0), (ALL, 2)):
            with self.subTest(scope=headers['X-WakeUp-Scope']):
                data = self.client.post(LINK, headers=headers).json['data']
                self.assertEqual((data['course_count'], data['exam_count'], data['count']),
                                 (courses, 1, courses + 1))
                self.assertEqual(data['skipped_exams'], 1)
                self.assertIn('1 场', data['notice'])
                file = self.client.get(FILE, headers=headers)
                self.assertEqual(file.headers['X-WakeUp-Skipped-Exams'], '1')
                self.assertEqual(file.headers['X-WakeUp-Exam-Count'], '1')
                self.assertEqual(file.headers['X-WakeUp-Course-Count'], str(courses))
                csv_rows = list(csv.reader(io.StringIO(file.text)))[1:]
                self.assertEqual(len(csv_rows), courses + 1)
                title = '【考试】08:30-10:00 计算机网络'
                location = '逸夫楼402 · 座位 07'
                self.assertIn([title, '5', '1', '2', '期末', location, '17'], csv_rows)
                ticket = data['path'].split('#')[1]
                page = self.client.post(READ, data={'ticket': ticket}, headers=AUTH)
                self.assertEqual(page.status_code, 200)
                table = BeautifulSoup(page.text, 'html.parser').select_one('table.displayTag')
                self.assertEqual(len(table.select('tbody tr')), courses + 1)
                cells = [cell.text for cell in table.select('tr[data-exam] td')]
                self.assertEqual(cells, [title, '期末', '17周', '5', '1', '2', '', location])
                for content in (file.text, page.text):
                    self.assertEqual('高等数学' in content, bool(courses))
                    self.assertNotIn('sensitive-field', content)
                self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 410)

    def test_scope_is_chosen_by_issuer_and_snapshot_checks_only_selected_data(self):
        self.exams.write_text(json.dumps({'17': [FINAL]}))
        for endpoint, method in ((LINK, self.client.post), (FILE, self.client.get)):
            self.assertEqual(method(endpoint, headers={**AUTH, 'X-WakeUp-Scope': 'invalid'}).status_code, 400)
        with patch('routes.wakeup_routes.get_exams', side_effect=AssertionError('course-only read exams')):
            self.assertNotIn('计算机网络', self.client.get(FILE, headers=AUTH).text)
            ticket = self.issue()
            response = self.client.post(READ, data={'ticket': ticket, 'scope': 'all'}, headers=ALL)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('计算机网络', response.text)
        with patch('routes.wakeup_routes.read_raw_schedule', side_effect=AssertionError('exam-only read courses')):
            ticket = self.issue(EXAMS)
            self.cache.write_text('{}')
            self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 200)
        ticket = self.issue(ALL)
        self.exams.write_text(json.dumps({'17': [{**FINAL, '座位号': '08'}]}))
        self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 410)

    def test_independent_staleness_and_missing_times(self):
        self.exams.write_text(json.dumps({'17': [{**FINAL, '考试时间': '12:30-13:00'}]}))
        self.assertEqual(self.client.post(LINK, headers=EXAMS).status_code, 409)
        self.assertEqual(self.client.get(FILE, headers=EXAMS).status_code, 409)
        self.exams.write_text(json.dumps({'17': [FINAL]}))
        reset = time.time_ns() - 30_000_000_000
        self.config['semester_cache_reset_at_ns'] = reset
        os.utime(self.exams, ns=(reset - 1, reset - 1))
        self.assertEqual(self.client.get(FILE, headers=EXAMS).status_code, 409)
        data = self.client.post(LINK, headers=ALL).json['data']
        self.assertEqual((data['course_count'], data['exam_count']), (2, 0))
        self.assertIn('过期', data['notice'])
        os.utime(self.exams, None)
        os.utime(self.cache, ns=(reset - 1, reset - 1))
        data = self.client.post(LINK, headers=ALL).json['data']
        self.assertEqual((data['course_count'], data['exam_count']), (0, 1))
        self.assertIn('请先更新课表', data['notice'])

    def test_old_links_migrate_to_courses_only(self):
        self.exams.write_text(json.dumps({'17': [FINAL]}))
        ticket = self.issue()
        with get_db() as conn:
            conn.execute('ALTER TABLE wakeup_links DROP COLUMN export_scope')
        init_db()
        init_db()
        page = self.client.post(READ, data={'ticket': ticket}, headers=ALL)
        self.assertIn('高等数学', page.text)
        self.assertNotIn('计算机网络', page.text)

    def test_expiration_replacement_and_updated_schedule(self):
        expired = self.issue()
        with patch('routes.wakeup_routes.time.time', return_value=time.time() + 301):
            self.assertEqual(self.client.post(READ, data={'ticket': expired}).status_code, 410)
        old = self.issue()
        new = self.issue()
        self.assertEqual(self.client.post(READ, data={'ticket': old}).status_code, 410)
        self.cache.write_text(json.dumps({1: [ENGLISH]}))
        self.assertEqual(self.client.post(READ, data={'ticket': new}).status_code, 410)
        old_term = self.issue()
        self.config['semester_start'] = '2027-03-01'
        self.assertEqual(self.client.post(READ, data={'ticket': old_term}).status_code, 410)
        rebound = self.issue()
        with get_db() as conn:
            conn.execute("UPDATE users SET username='student-b' WHERE device_id='browser-only'")
        (self.root / 'student-b').mkdir()
        (self.root / 'student-b' / 'schedule.json').write_bytes(self.cache.read_bytes())
        self.assertEqual(self.client.post(READ, data={'ticket': rebound}).status_code, 410)

    def test_reset_even_with_identical_content_and_broken_cache(self):
        ticket = self.issue()
        self.config['semester_cache_reset_at_ns'] = 1
        self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 410)
        ticket = self.issue()
        self.cache.write_text('{')
        self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 410)
        self.assertEqual(self.client.get(FILE, headers=AUTH).status_code, 409)
        self.assertEqual(self.client.post(LINK, headers=AUTH).status_code, 409)

    def test_temporary_session_isolation(self):
        sid = 'a' * 32
        folder = self.root / 'temporary' / sid
        folder.mkdir(parents=True)
        (folder / 'schedule.json').write_text(json.dumps({2: [ENGLISH]}))
        with get_db() as conn:
            conn.execute('INSERT INTO temporary_sessions VALUES (?,?,?,?)',
                         ('browser-only', sid, 'student-a', int(time.time()) + 90))
        issued = self.client.post(LINK, headers=AUTH).json['data']
        self.assertLessEqual(issued['expires_in'], 90)
        reply = self.client.post(READ, data={'ticket': issued['path'].split('#')[1]})
        self.assertIn('听力', reply.text)
        self.assertNotIn('高等数学', reply.text)
        ticket = self.issue()
        self.cache.write_bytes((folder / 'schedule.json').read_bytes())
        with get_db() as conn:
            conn.execute('DELETE FROM temporary_sessions')
        self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 410)

    def test_temporary_exam_cache_cannot_leak_across_sessions_or_outlive_login(self):
        sid = 'b' * 32
        folder = self.root / 'temporary' / sid
        folder.mkdir(parents=True)
        self.exams.write_text(json.dumps({'17': [FINAL]}))
        (folder / 'exams.json').write_text(json.dumps({'17': [{**FINAL, '座位号': '59'}]}))
        end = int(time.time()) + 60
        with get_db() as conn:
            conn.execute('INSERT INTO temporary_sessions VALUES (?,?,?,?)',
                         ('browser-only', sid, 'student-a', end))
        file = self.client.get(FILE, headers=EXAMS)
        self.assertIn('座位 59', file.text)
        self.assertNotIn('座位 07', file.text)
        page = self.client.post(READ, data={'ticket': self.issue(EXAMS)})
        self.assertIn('座位 59', page.text)
        self.assertNotIn('座位 07', page.text)
        # 只模拟导出过程中到期，不影响认证入口和其他模块的系统时钟。
        with patch('routes.wakeup_routes.time') as clock:
            clock.time.return_value = end
            self.assertEqual(self.client.get(FILE, headers=EXAMS).status_code, 401)
        ticket = self.issue(EXAMS)
        with get_db() as conn:
            conn.execute('DELETE FROM temporary_sessions')
        self.assertEqual(self.client.post(READ, data={'ticket': ticket}).status_code, 410)

    def test_only_one_concurrent_reader(self):
        self.exams.write_text(json.dumps({'17': [FINAL]}))
        ticket = self.issue(ALL)
        barrier = Barrier(6)

        def consume(_):
            client = self.app.test_client()
            barrier.wait(timeout=10)
            return client.post(READ, data={'ticket': ticket}).status_code

        with ThreadPoolExecutor(max_workers=6) as workers:
            self.assertEqual(sorted(workers.map(consume, range(6))), [200] + [410] * 5)


if __name__ == '__main__':
    unittest.main()
