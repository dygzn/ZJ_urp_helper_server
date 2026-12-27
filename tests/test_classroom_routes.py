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
        raw.mkdir(parents=True)
        courses = [{'校区': '东校区', '教学楼': 'A', '教室': room, '星期': 1, '节次': start, '节数': 2}
                   for room, start in [('201', 7), ('202', 1), ('305', 1)]]
        (raw / 'schedule.json').write_text(dumps({'1': courses}), encoding='utf8')
        for mock in [
            patch.multiple(classroom_service, _ROOT=folder/'users', _CACHE=folder/'index.json'),
            patch.object(study_service, 'read_raw_schedule', return_value={'1': [dict(courses[0], 星期=2)]}),
            patch.object(study_service, 'get_exams', return_value=[]),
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
        self.assertEqual(weekly.json['data']['entries'], [dict(s, day=1) for s in data['segments']])
        self.assertEqual(weekly.json['data']['skipped'][0]['day'], 2)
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
