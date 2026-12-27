import unittest
from unittest.mock import patch

from flask import Flask
from routes.data_routes import data_bp


class ClassroomRoutes(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        self.client = app.test_client()
        self.config = {'semester_start': '2026-03-02'}
        for target, value in [
            ('auth.get_user_by_device', {'username': 'demo'}),
            ('routes.data_routes.get_config', self.config),
            ('services.classroom_service.query_classrooms', {
                'available_weeks': [2], 'total': 1, 'rooms': [], 'updated_at': '2026-03-03 12:00:00',
            }),
        ]:
            mock = patch(target, return_value=value)
            self.query = mock.start()
            self.addCleanup(mock.stop)

    def test_binding_required(self):
        with patch('auth.get_user_by_device', return_value=None):
            self.assertFalse(self.client.get('/api/classrooms').json['success'])
        self.query.assert_not_called()

    def test_sunday_and_range(self):
        result = self.client.get('/api/classrooms?date=2026-03-15&start=2&end=5')
        self.assertTrue(result.json['success'])
        self.query.assert_called_once_with(self.config, 2, 7, 2, 5)
        self.assertNotIn('demo', result.get_data(as_text=True))

    def test_invalid_input(self):
        for args in ('date=bad', 'date=2026-03-01&start=1&end=2',
                     'date=2026-03-02&start=2&end=1', 'date=2026-03-02&start=1'):
            self.assertEqual(self.client.get('/api/classrooms?' + args).status_code, 400)
        self.query.assert_not_called()

    def test_default_period(self):
        result = self.client.get('/api/classrooms')
        self.assertTrue(result.json['success'])
        data = result.json['data']
        self.assertTrue(data['first'] <= data['date'] <= data['last'])
        self.assertTrue(1 <= data['start'] == data['end'] <= 10)


class StudyRoutes(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from services import classroom_service, study_service
        from json import dumps

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        raw = folder / 'users' / 'demo'
        self.raw = raw
        raw.mkdir(parents=True)
        courses = [{'校区': '东校区', '教学楼': 'A', '教室': room, '星期': 1, '节次': start, '节数': 2}
                   for room, start in [('201', 7), ('202', 1), ('305', 1)]]
        (raw / 'schedule.json').write_text(dumps({'1': courses}), encoding='utf8')
        for mock in [
            patch.multiple(classroom_service, _ROOT=folder/'users', _CACHE=folder/'index.json'),
            patch.object(study_service, 'read_raw_schedule', return_value={'1': [dict(courses[0], 星期=2)]}),
            patch.object(study_service, 'get_exams', return_value=[]),
            patch('services.urp_service.verified_exam_slots', return_value=[]),
            patch.object(study_service, 'is_calendar_cache_stale', return_value=False),
            patch('auth.get_user_by_device', return_value={'username':'demo'}),
            patch('routes.data_routes.get_config', return_value={'semester_start': '2026-03-02'}),
        ]:
            mock.start()
            self.addCleanup(mock.stop)
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        self.client = app.test_client()

    def post(self, payload):
        return self.client.post('/api/classrooms/study', json=payload)

    def test_once_uses_period_and_reports_occupied_rooms(self):
        from json import dumps
        exam = dict(校区='东校区', 教学楼='A', 教室='２０１', 考试星期='1', 考试时间='09：00至09：55',
                    课程='不可公开的考试名称', 座位号='9876')
        other = self.raw.parent / 'other'
        other.mkdir()
        (other / 'exams.json').write_text(dumps({'1': [exam, dict(exam, 教室='202')],
                                                '2': [dict(exam, 教室='501')]}))
        (other / 'schedule.json').write_text(dumps({'1': [
            dict(校区='东校区', 教学楼='B', 教室='201', 星期=2, 节次=1)]}))

        def query(period, date='2026-03-02'):
            result = self.client.get('/api/classrooms', query_string=dict(mode='once', date=date, period=period))
            self.assertEqual(result.status_code, 200)
            self.assertIn('no-store', result.headers['Cache-Control'])
            data = result.json['data']
            self.assertEqual(data['period'], period)
            self.assertEqual(data['periods'][0], [500, 545])
            self.assertEqual(len(data['periods']), 10)
            self.assertNotIn('segments', data)
            self.assertNotIn('不可公开', str(data))
            self.assertNotIn('9876', str(data))
            return {r['name']: (r['course'], r['exam'], r['covered']) for r in data['rooms']}

        first = query(1)
        self.assertEqual(first['东校区 A 201'], (False, True, True))
        self.assertEqual(first['东校区 A 202'], (True, True, True))
        self.assertEqual(first['东校区 A 305'], (True, False, True))
        self.assertEqual(first['东校区 B 201'], (False, False, True))
        self.assertEqual(query(2)['东校区 A 201'], (False, True, True))
        self.assertEqual(query(3)['东校区 A 201'], (False, False, True))
        second_week = query(1, '2026-03-09')
        self.assertEqual(second_week['东校区 A 501'], (False, True, False))
        self.assertEqual(second_week['东校区 A 201'], (False, False, False))
        catalog = self.client.get('/api/classrooms?mode=once').json['data']
        self.assertEqual({room['name'] for room in catalog['rooms']}, set(first))
        self.assertEqual(set(catalog['rooms'][0]), {'name', 'campus', 'building'})
        self.assertEqual(catalog['campus_periods']['高淳'][0], [480, 525])
        self.assertEqual(catalog['campus_periods']['仙林'][0], [500, 545])

    def test_once_rejects_ranges_and_bad_dates(self):
        for args in ('date=2026-03-02&start=1&end=2', 'date=2026-03-02&period=11',
                     'period=1', 'date=2026-03-01&period=1', 'date=2026-03-02&period=0'):
            self.assertEqual(self.client.get('/api/classrooms?mode=once&' + args).status_code, 400)

    def test_transfer_and_weekly_skip(self):
        prefs = dict(start=500, end=1065, campus='东校区', building='A')
        single = self.post(dict(prefs, date='2026-03-02'))
        self.assertEqual(single.status_code, 200)
        data = single.json['data']
        self.assertEqual([s['name'] for s in data['segments']], ['东校区 A 201', '东校区 A 202'])
        self.assertEqual(data['rooms'], [])
        self.assertEqual(data['periods'][0], [500, 545])
        self.assertEqual(data['buildings'], {'东校区':['A']})
        weekly = self.post(dict(week=1, first='2026-03-02', slots=[dict(prefs, day=d) for d in [1, 2]]))
        rows = weekly.json['data']['entries']
        self.assertEqual([r for r in rows if r['day']==1], [dict(s, day=1) for s in data['segments']])
        self.assertEqual([(r['start'], r['end']) for r in rows if r['day']==2], [(500,965)])
        self.assertIn('no-store', weekly.headers['Cache-Control'])

    def test_invalid_or_unbound(self):
        self.assertEqual(self.post({}).status_code, 200)
        with patch('auth.get_user_by_device', return_value=None):
            self.assertFalse(self.post({}).json['success'])
        for args in [dict(date='2026-03-02', start=9, end=18), dict(date='2026-03-02', start=555, end=555),
                     dict(date='2026-02-23', start=500, end=600), dict(date='2026-03-02', start=500, end='600'),
                     dict(week=1, first='2026-03-02', slots=[dict(day=False, start=500, end=600)]),
                     dict(week=1, first='2026-03-02', slots=[None]*22)]:
            self.assertEqual(self.post(args).status_code, 400)
