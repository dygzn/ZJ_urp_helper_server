"""单周预览、取消及调整均使用隔离的教务样本和 SQLite。"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask

import database
from routes.data_routes import data_bp
from services import classroom_service, urp_service
from services.personal_schedule_service import CHINA
from services.study_service import saved_study_entries


class StudyPreviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = '2026-09-07'
        self.config = dict(semester_start=self.first, database={
            'type': 'sqlite', 'sqlite_path': str(root / 'plans.db')})
        database.init_db(self.config)
        for account in ['alice', 'bob', 'other']:
            (root / 'users' / account).mkdir(parents=True)
        own = root/'users'/'alice'
        self.root = root
        self.exam_file = own/'exams.json'
        self.refresh = self.enterContext(patch.object(urp_service, 'update_daily_exams', return_value=None))
        self.enterContext(patch('requests.sessions.Session.request', side_effect=AssertionError('禁止联网')))
        self.course = dict(校区='东', 教学楼='A', 教室='201', 星期=1, 节次=3, 节数=2)
        (own/'schedule.json').write_text(json.dumps({'1': [self.course]}))
        (own/'exams.json').write_text(json.dumps({'1': [dict(考试星期='1', 课程='考试', 考试时间='13:00-14:00')]}))
        (root/'users'/'other'/'schedule.json').write_text(json.dumps({
            '1': [dict(self.course, 星期=2)], '2': [self.course]}))
        self.enterContext(patch.multiple(classroom_service, _ROOT=root/'users', _CACHE=root/'index.json'))
        self.enterContext(patch('routes.data_routes.get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, 'get_config', return_value=self.config))
        self.enterContext(patch.object(urp_service, 'user_data_file',
                                side_effect=lambda user, name: str(root/'users'/user/name)))
        self.enterContext(patch('auth.get_user_by_device', side_effect=lambda device:
                                {'username': 'bob' if device == 'guest' else 'alice'}))
        app = Flask(__name__)
        app.register_blueprint(data_bp)
        self.client = app.test_client()

    def submit(self, save=False, **values):
        payload = dict(account='alice', first=self.first, week=1, revision=0, start=500, end=1065)
        payload.update(values)
        return self.client.open('/api/study-plan' if save else '/api/study-plan/preview',
                                method='PUT' if save else 'POST', json=payload, headers={'X-Device-ID': 'phone'})

    def read(self, week=1, device='laptop'):
        return self.client.get('/api/study-plan', query_string=dict(week=week, first=self.first),
                               headers={'X-Device-ID': device}).json['data']

    def find(self, **values):
        payload = dict(account='alice', first=self.first, date=self.first, campus='仙林校区',
                       start=850, end=1065, dorm='D1', origin='dorm')
        payload.update(values)
        with patch('datetime.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026,9,7,8,55,tzinfo=CHINA)
            return self.client.post('/api/classrooms/find', json=payload, headers={'X-Device-ID':'phone'})

    def test_finder_selected_room_persists_and_revalidates_after_updated_exam(self):
        course = dict(self.course, 校区='仙林校区', 教学楼='教B', 星期=3)
        (self.root/'users'/'other'/'schedule.json').write_text(json.dumps({
            '1':[course,dict(course,教室='202'),dict(course,教学楼='国交楼'),dict(course,校区='高淳校区')]}))
        result = self.find(weekly=True)
        self.assertEqual(result.status_code, 200)
        self.assertIn('no-store', result.headers['Cache-Control'])
        days = result.json['data']['days']
        self.assertEqual(len(days), 7)
        self.assertNotIn('国交楼',str(days))
        self.assertNotIn('高淳',str(days))
        self.assertIsNone(self.find(campus='高淳校区').json['data']['days'][0]['choices'][0]['walk'])
        second = next(c for c in days[0]['choices'] if c['segments'][0]['name'].endswith('202'))
        self.assertGreater(second['walk'], 0)
        segment = second['segments'][0]
        self.assertEqual((segment['start'],segment['end']), (850,1065))
        self.assertEqual(self.read()['revision'], 0)
        slot = dict(day=1, campus='仙林校区', building='教B', room=segment['name'],
                    start=segment['start'], end=segment['end'])
        self.assertEqual(self.submit(True, slots=[slot]).status_code, 200)
        self.assertEqual(self.read()['entries'][0]['name'], '仙林校区 教B 202')
        self.assertEqual(self.read()['slots'], [slot])
        (self.root/'users'/'alice'/'exams.json').write_text(json.dumps({'1': [
            dict(校区='仙林校区',教学楼='B楼',教室='202',考试星期=1,考试时间='08:30–18:00')]}))
        self.assertFalse(self.read()['entries'])
        self.assertTrue(self.submit(True,revision=1,slots=[dict(slot,start=540)]).json['data']['not_saved'])
        self.assertEqual(self.read()['slots'], [slot])
        another = dict(slot,day=2)
        self.assertEqual(self.submit(True,revision=1,slots=[slot,another]).status_code,200)
        self.assertEqual(self.read()['entries'][0]['day'],2)
        self.assertEqual(self.read()['skipped'][0]['day'],1)
        self.assertEqual(self.submit(True,revision=1,slots=[]).status_code,409)

    def test_finder_checks_elapsed_part_of_today(self):
        # 查询时为 08:55，08:20 至 08:30 的考试仍须排除这间教室。
        course = dict(self.course, 校区='仙林校区', 教学楼='教B', 星期=3)
        other = self.root/'users'/'other'
        (other/'schedule.json').write_text(json.dumps({'1':[course,dict(course,教室='202')]}))
        (other/'exams.json').write_text(json.dumps({'1':[dict(course,考试星期=1,考试时间='08:20-08:30')]}))
        # 本人第三节另有课；这里只查本人空闲的前两节，专测教室已结束的考试。
        result = self.find(start=500, end=600, minimum=1, transfer=True)
        choices = result.json['data']['days'][0]['choices']
        self.assertEqual([item['segments'] for item in choices],
                         [[dict(name='仙林校区 教B 202',building='教B',start=500,end=600)]])

    def test_finder_invalid_options_and_identity(self):
        for changes in [dict(weekly=1),dict(dorm='D0'),dict(start=1065),dict(maxFloor=2,floor=2),
                        dict(preferences=['unknown']),dict(buildings='A'),dict(date='2026-09-06'),
                        dict(start=359),dict(origin='unknown'),dict(end=1381)]:
            self.assertEqual(self.find(**changes).status_code,400)
        self.assertEqual(self.find(account='bob').status_code,409)
        self.assertEqual(self.find(first='2026-09-14').status_code,409)
        self.assertFalse(self.client.post('/api/classrooms/find',json={}).json['success'])

    def test_preview_only_and_free_gaps(self):
        preview = self.submit().json['data']
        self.assertFalse(preview['confirmed'])
        slots = preview['slots']
        self.assertEqual({s['day'] for s in slots}, set(range(1, 8)))
        for day, expected in [(1, [(500, 615), (715, 780), (840, 1065)]),
                              (2, [(500, 615), (715, 1065)]), (3, [(500, 1065)])]:
            self.assertEqual([(s['start'], s['end']) for s in slots if s['day'] == day], expected)
        self.assertEqual({e['name'] for e in preview['entries']}, {'东 A 201'})
        self.assertEqual(self.submit(start=600, end=615).json['data']['slots'], [])
        self.assertEqual(self.submit(building='不存在').json['data']['slots'], [])
        self.assertEqual(self.read()['revision'], 0)
        self.assertEqual(saved_study_entries('alice', self.config, 1, 25), [])

    def test_cancel_adjust_save_and_reopen(self):
        slots = self.submit().json['data']['slots'][1:]
        slots[0]['start'] = 740
        self.assertEqual(self.submit(slots=slots).json['data']['slots'], slots)
        self.assertEqual(self.read()['slots'], [])
        result = self.submit(True, slots=slots).json['data']
        self.assertTrue(result['confirmed'])
        self.assertEqual(self.read(), result)
        self.assertFalse(self.read(2)['confirmed'])
        self.assertFalse(self.read(device='guest')['confirmed'])
        self.assertEqual(self.submit(True, slots=[]).status_code, 409)
        self.assertEqual(self.submit(revision=1).json['data'], result)
        self.assertFalse(self.submit(revision=1, replace=True).json['data']['confirmed'])
        self.assertEqual(self.read(), result)
        with patch.object(urp_service, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 9, 7, 12, 25, tzinfo=CHINA)
            stamp = clock.now.return_value.timestamp()
            os.utime(self.exam_file, (stamp, stamp))
            agenda = urp_service.get_urgent_event('alice')
        self.assertEqual(agenda['current']['type'], 'study')
        self.assertEqual(agenda['current']['time'], '12:20-13:00')
        self.assertEqual(self.submit(True, revision=1, week=2, slots=[]).status_code, 200)
        self.assertEqual(self.read()['slots'], slots)
        self.assertTrue(self.submit(week=2, revision=2).json['data']['confirmed'])
        self.assertEqual(self.submit(week=2, revision=2).json['data']['slots'], [])

    def test_revalidate_at_confirmation(self):
        for save in (False, True):
            for day, start in ((1, 620), (1, 795), (2, 620)):
                payload = [dict(day=day, start=start, end=start+30)]
                data = self.submit(save, slots=payload).json['data']
                self.assertFalse(data['entries'])
                self.assertTrue(data['skipped'])
                self.assertFalse(data['confirmed'])
        self.assertEqual(self.submit(account='bob').status_code, 409)
        self.assertFalse(self.read()['confirmed'])

    def test_independent_week_overrides_for_legacy_repeating_plan(self):
        old = dict(day=4, start=750, end=870, campus='', building='')
        response = self.client.put('/api/study-plan', headers={'X-Device-ID':'phone'},
                                   json=dict(account='alice', first=self.first, revision=0, slots=[old]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.submit(revision=1).json['data']['slots'], [old])
        self.assertEqual(self.submit(True, revision=1, slots=[]).status_code, 200)
        self.assertEqual(self.read(1)['slots'], [])
        self.assertEqual(self.read(2)['slots'], [old])
        self.assertEqual([s['week'] for s in saved_study_entries('alice', self.config, 1, 25)], [2])

    def test_time_and_revision_errors_never_write(self):
        for changes in [dict(week=26), dict(week=True), dict(start=359), dict(end=500),
                        dict(slots=[dict(day=8, start=500, end=600)])]:
            self.assertEqual(self.submit(**changes).status_code, 400)
        self.assertEqual(self.submit(first='2026-03-02').status_code, 409)
        self.assertEqual(self.submit(revision=7).status_code, 409)
        self.assertEqual(self.read()['revision'], 0)

    def test_fresh_empty_exams_does_not_trigger_refresh(self):
        self.exam_file.write_text('{}')
        preview = self.submit().json['data']
        self.assertTrue(any(s['day'] == 1 and s['start'] <= 780 and s['end'] >= 840
                            for s in preview['slots']))
        self.assertTrue(self.read()['exams_verified'])
        self.refresh.assert_not_called()

    def test_refresh_before_generation_for_missing_yesterday_or_previous_semester(self):
        for condition in ['missing', 'yesterday', 'previous_semester']:
            with self.subTest(condition=condition):
                self.exam_file.write_text('{}')
                self.refresh.reset_mock()
                if condition == 'missing':
                    self.exam_file.unlink()
                elif condition == 'yesterday':
                    old = (datetime.now(CHINA) - timedelta(days=1)).timestamp()
                    os.utime(self.exam_file, (old, old))
                else:
                    self.config['semester_cache_reset_at_ns'] = self.exam_file.stat().st_mtime_ns
                    earlier = self.config['semester_cache_reset_at_ns'] - 1_000_000
                    os.utime(self.exam_file, ns=(earlier, earlier))
                    for path in (self.root/'users').glob('*/schedule.json'):
                        path.touch()

                def publish(user, *, ensure_cache):
                    self.assertTrue(ensure_cache)
                    self.assertEqual(user['username'], 'alice')
                    self.exam_file.write_text(json.dumps({'1': [dict(考试星期='3', 考试时间='09:00-11:00')]}))

                self.refresh.side_effect = publish
                response = self.submit()
                self.assertEqual(response.status_code, 200)
                self.refresh.assert_called_once()
                wednesday = [s for s in response.json['data']['slots'] if s['day'] == 3]
                self.assertTrue(wednesday)
                self.assertFalse(any(s['start'] < 660 and s['end'] > 540 for s in wednesday))

    def test_failed_exam_refresh_blocks_new_plan_and_keeps_existing_confirmation(self):
        original = dict(day=3, start=800, end=900, campus='', building='')
        self.assertEqual(self.submit(True, slots=[original]).status_code, 200)
        self.exam_file.unlink()
        previous = self.read()
        self.refresh.assert_not_called()
        self.assertEqual(previous['slots'], [original])
        for save, changes in [(False, dict(replace=True)), (False, dict(slots=[dict(original,start=810)])),
                              (True, dict(slots=[dict(original,start=810)]))]:
            with self.subTest(save=save, changes=changes):
                response = self.submit(save, revision=1, **changes)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json['code'], 'EXAMS_UNVERIFIED')
                self.assertIn('考试', response.json['message'])
                self.assertEqual(self.read(), previous)
        self.assertFalse(previous['exams_verified'])

    def test_stale_or_corrupt_cache_never_means_empty_when_refresh_fails(self):
        for value in ['{}', '{', 'null']:
            with self.subTest(value=value):
                self.exam_file.write_text(value)
                if value == '{}':
                    old = (datetime.now(CHINA) - timedelta(days=1)).timestamp()
                    os.utime(self.exam_file, (old, old))
                response = self.submit()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json['code'], 'EXAMS_UNVERIFIED')
                self.assertEqual(self.read()['revision'], 0)

    def test_save_rechecks_new_exam_after_preview(self):
        self.exam_file.write_text('[]')
        slot = dict(day=3, start=780, end=840)
        self.assertEqual(self.submit(slots=[slot]).status_code, 200)
        self.exam_file.write_text(json.dumps({'1': [dict(考试星期='3', 考试时间='13:30-14:30')]}))
        result = self.submit(True, slots=[slot]).json['data']
        self.assertEqual([(s['start'],s['end']) for s in result['slots']], [(780,810)])
        self.assertEqual(self.read()['revision'], 1)
        self.refresh.assert_not_called()

    def test_confirmed_reminders_recheck_fresh_exam_without_rewriting_plan(self):
        slot = dict(day=3, start=780, end=840, campus='', building='')
        self.exam_file.write_text('{}')
        self.assertEqual(self.submit(True, slots=[slot]).status_code, 200)
        self.assertEqual(len(saved_study_entries('alice', self.config, 1, 1)), 1)
        self.exam_file.write_text(json.dumps({'1': [dict(考试星期='3', 考试时间='13:30-14:30')]}))
        kept = saved_study_entries('alice', self.config, 1, 1)
        self.assertEqual([(s['start'],s['end']) for s in kept], [(780,810)])
        self.assertEqual(self.read()['slots'], [dict(slot,end=810)])
        from services.study_plan_service import read_plan
        self.assertEqual(read_plan('alice',self.config)['weeks']['1'],[slot])
        self.assertEqual(self.read()['revision'], 1)
        self.refresh.assert_not_called()

    def test_single_cancel_preserves_other_stored_times_and_rooms(self):
        from services.study_plan_service import read_plan
        first = dict(day=3, start=500, end=600, campus='东', building='A', room='东 A 201')
        later = dict(first, start=780, end=900)
        tomorrow = dict(later, day=4)
        self.assertEqual(self.submit(True, slots=[first, later, tomorrow]).status_code, 200)
        self.exam_file.write_text(json.dumps({'1': [
            dict(考试星期='3', 考试时间='13:30-14:00'), dict(考试星期='4', 考试时间='14:00-15:00')
        ]}))
        self.assertEqual(self.read()['slots'], [
            first, dict(later, end=810), dict(later, start=840), dict(tomorrow, end=840)])
        change = dict(target=dict(day=3, start=780, end=810), replacements=[])
        result = self.submit(True, revision=1, change=change)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['data'], self.read())
        self.assertEqual(self.read()['slots'], [first, dict(later, start=840), dict(tomorrow, end=840)])
        # 仅移除刚刚确认的有效片段。其他时段中因考试临时隐藏的分钟不应被一同写掉。
        self.assertEqual(read_plan('alice', self.config)['weeks']['1'],
                         [first, dict(later, start=810), tomorrow])
        self.assertEqual(self.submit(True, revision=1, change=change).status_code, 409)
        self.assertEqual(self.submit(True, revision=2, change=change).status_code, 409)
        self.assertEqual(self.read()['revision'], 2)
        self.refresh.assert_not_called()

    def test_week_edit_and_legacy_replay_preserve_temporary_gaps_until_explicit_replan(self):
        wed = dict(day=3, start=780, end=900, campus='东', building='A', room='东 A 201')
        thu = dict(wed, day=4)
        exam = json.dumps({'1': [dict(考试星期='3', 考试时间='13:30-14:00')]})
        for mode in ('legacy', 'changes', 'replace'):
            with self.subTest(mode=mode):
                revision = self.read()['revision']
                self.assertEqual(self.submit(True, revision=revision, slots=[wed, thu]).status_code, 200)
                self.exam_file.write_text(exam)
                visible = self.read()['slots']
                self.assertEqual(visible, [dict(wed, end=810), dict(wed, start=840), thu])
                # 旧页面取消周四只传剩余列表，新页面只提交用户明确选择的目标。
                payload = dict(slots=visible[:-1])
                if mode == 'changes':
                    payload = dict(changes=dict(targets=[thu], replacements=[]))
                elif mode == 'replace':
                    payload['replace'] = True
                result = self.submit(True, revision=revision+1, **payload)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json['data']['slots'], visible[:-1])
                self.exam_file.write_text('{}')
                self.assertEqual(self.read()['slots'], visible[:-1] if mode == 'replace' else [wed])
        self.refresh.assert_not_called()

    def test_legacy_partial_week_cannot_write_a_disappeared_exam_gap(self):
        from services.study_plan_service import read_plan
        wed = dict(day=3, start=780, end=900, campus='东', building='A', room='东 A 201')
        thu = dict(wed, day=4)
        self.assertEqual(self.submit(True, slots=[wed, thu]).status_code, 200)
        for time in ('13:30-14:00', '13:00-13:30', '14:30-15:00'):
            with self.subTest(time=time):
                self.exam_file.write_text(json.dumps({'1': [dict(考试星期='3', 考试时间=time)]}))
                visible = self.read()['slots']
                self.exam_file.write_text('{}')
                # 用户仅删除周四，周三的临时冲突已消失，旧列表无法说明哪段是用户主动删的。
                response = self.submit(True, revision=1, slots=visible[:-1])
                self.assertEqual(response.status_code, 409)
                self.assertIn('刷新', response.json['message'])
                self.assertEqual(read_plan('alice', self.config)['weeks']['1'], [wed, thu])
        # 新界面明确传操作目标，即使考试撤销也能直接完成。
        reply = self.submit(True, revision=1, changes=dict(targets=[thu], replacements=[]))
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json['data']['slots'], [wed])

    def test_multiple_edits_only_replace_target_minutes_and_revalidate_together(self):
        from services.study_plan_service import read_plan
        wed = dict(day=3, start=780, end=900, campus='东', building='A', room='东 A 201')
        thu = dict(wed, day=4)
        fri = dict(wed, day=5, start=500)
        self.submit(True, slots=[wed, thu, fri])
        schedule = self.exam_file.with_name('schedule.json')
        original = schedule.read_bytes()
        schedule.write_text(json.dumps({'1': [self.course, dict(self.course, 星期=5)]}))
        self.exam_file.write_text(json.dumps({'1': [dict(考试星期='3', 考试时间='13:30-14:00')]}))
        visible = self.read()['slots']
        self.assertEqual(visible, [dict(wed, end=810), dict(wed, start=840), thu,
                                   dict(fri, end=615), dict(fri, start=715)])
        moved = dict(thu, start=940, end=1000)
        changes = dict(targets=[visible[0], thu], replacements=[moved])
        # 预览后新考试占用，整组修改都不能落盘。
        self.exam_file.write_text(json.dumps({'1': [dict(考试星期='4', 考试时间='16:00-16:30')]}))
        result = self.submit(True, revision=1, changes=changes)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json['data']['not_saved'])
        self.assertEqual(read_plan('alice', self.config)['weeks']['1'], [wed, thu, fri])
        self.exam_file.write_text('{}')
        self.assertEqual(self.submit(True, revision=1, changes=changes).status_code, 200)
        self.assertEqual(self.submit(True, revision=1, changes=changes).status_code, 409)
        schedule.write_bytes(original)
        self.assertEqual(self.read()['slots'], [dict(wed, start=810), moved, fri])
        self.assertEqual(self.read()['revision'], 2)

    def test_cancel_all_visible_fragments_differs_from_clearing_the_week(self):
        wed = dict(day=3, start=780, end=900, campus='东', building='A', room='东 A 201')
        self.submit(True, slots=[wed])
        self.exam_file.write_text(json.dumps({'1': [dict(考试星期='3', 考试时间='13:30-14:00')]}))
        cancel = dict(targets=self.read()['slots'], replacements=[])
        result = self.submit(True, revision=1, changes=cancel).json['data']
        self.assertTrue(result['confirmed'])
        self.assertEqual(result['entries'], [])
        self.exam_file.write_text('{}')
        self.assertEqual(self.read()['slots'], [dict(wed, start=810, end=840)])
        # 旧版直接清空整周时仍保留已确认的空列表。
        self.assertEqual(self.submit(True, revision=2, slots=[]).status_code, 200)
        self.assertTrue(self.read()['confirmed'])
        self.assertEqual(self.read()['slots'], [])

    def test_week_change_validation_never_overwrites_the_current_plan(self):
        slot = dict(day=3, start=780, end=900, campus='', building='')
        other = dict(slot, start=900, end=1000)
        self.submit(True, slots=[slot, other])
        change = dict(targets=[slot], replacements=[])
        for invalid in (dict(changes=None), dict(changes={}), dict(changes=dict(change, targets=[])),
                        dict(changes=dict(change, targets=[slot,slot])),
                        dict(changes=dict(change, replacements=[dict(slot, day=4)])),
                        dict(changes=change, slots=[]), dict(changes=change, replace=True),
                        dict(changes=change, additions=[other]), dict(slots=[], replace=1)):
            self.assertEqual(self.submit(True, revision=1, **invalid).status_code, 400)
        self.assertEqual(self.submit(revision=1, changes=change).status_code, 400)
        for invalid in (dict(change, targets=[dict(slot, end=950)]), dict(change, replacements=[other])):
            self.assertEqual(self.submit(True, revision=1, changes=invalid).status_code, 409)
        self.assertEqual(self.read()['revision'], 1)
        self.assertEqual(self.read()['slots'], [slot, other])

    def test_finder_adds_only_available_minutes_without_shortening_other_sessions(self):
        from services.study_plan_service import read_plan
        old = dict(day=3, start=780, end=900, campus='东', building='A', room='东 A 201')
        other = dict(old, day=4)
        self.submit(True, slots=[old, other])
        self.exam_file.write_text(json.dumps({'1':[
            dict(考试星期='3', 考试时间='13:30-14:00'), dict(考试星期='4', 考试时间='13:30-14:30')
        ]}))
        addition = dict(day=3, start=800, end=860, campus='东', building='A')
        result = self.submit(True, revision=1, additions=[addition]).json['data']
        self.assertTrue(result['confirmed'])
        self.assertTrue(result['adjusted'])
        self.assertEqual(read_plan('alice', self.config)['weeks']['1'], [
            dict(old, end=800), dict(addition, end=810), dict(old, start=810, end=840),
            dict(addition, start=840), dict(old, start=860), other])
        self.assertEqual(self.read()['entries'], result['entries'])
        for values in [dict(additions=[]), dict(additions=[addition], slots=[]),
                       dict(additions=[addition], change={})]:
            self.assertEqual(self.submit(True, revision=2, **values).status_code, 400)
        self.assertEqual(self.submit(True, revision=1, additions=[addition]).status_code, 409)
        blocked = dict(addition, start=810, end=840)
        self.assertTrue(self.submit(True, revision=2, additions=[blocked]).json['data']['not_saved'])
        self.assertEqual(self.read()['revision'], 2)
        self.exam_file.write_text('{}')
        self.assertEqual(self.read()['slots'][-1], other)

    def test_single_change_is_week_scoped_and_does_not_clear_a_failed_edit(self):
        slot = dict(day=3, start=780, end=840, campus='', building='')
        self.assertEqual(self.client.put('/api/study-plan', headers={'X-Device-ID':'phone'},
                         json=dict(account='alice', first=self.first, revision=0, slots=[slot])).status_code, 200)
        change = dict(target=slot, replacements=[dict(slot, start=800, end=900)])
        self.exam_file.write_text(json.dumps({'1':[dict(考试星期='3', 考试时间='14:10-15:00')]}))
        result = self.submit(True, revision=1, change=change)
        self.assertTrue(result.json['data']['not_saved'])
        self.assertEqual(self.read()['slots'], [slot])
        self.assertEqual(self.read()['revision'], 1)
        self.exam_file.write_text('{}')
        self.assertEqual(self.submit(True, revision=1, change=change).status_code, 200)
        self.assertEqual(self.read()['slots'], change['replacements'])
        self.exam_file.unlink()
        cancel = dict(target=change['replacements'][0], replacements=[])
        self.assertEqual(self.submit(True, revision=2, change=cancel).status_code, 200)
        self.assertTrue(self.read()['confirmed'])
        self.assertEqual(self.read()['slots'], [])
        self.assertEqual(self.read(2)['slots'], [slot])
        self.refresh.assert_not_called()

    def test_malformed_or_stale_single_change_never_writes(self):
        slot = dict(day=3, start=780, end=840, campus='', building='')
        other = dict(slot, start=840, end=900)
        self.submit(True, slots=[slot, other])
        change = dict(target=slot, replacements=[])
        for values in [dict(change=None), dict(change={}), dict(change=dict(target=slot)),
                       dict(change=change, slots=[]), dict(change=dict(change, target=dict(slot, day=True))),
                       dict(change=dict(change, replacements=[dict(slot, day=2)]))]:
            with self.subTest(values=values):
                self.assertEqual(self.submit(True, revision=1, **values).status_code, 400)
        for values in [dict(account='bob'), dict(first='2026-03-02'), dict(week=2),
                       dict(change=dict(change, replacements=[dict(slot, end=870)])),
                       dict(change=dict(change, target=dict(slot, end=900)))]:
            self.assertEqual(self.submit(True, revision=1, **{'change':change, **values}).status_code, 409)
        self.assertEqual(self.submit(revision=1, change=change).status_code, 400)
        self.assertEqual(self.read()['revision'], 1)
        self.assertEqual(self.read()['slots'], [slot, other])

    def test_exam_change_during_confirmation_rolls_back_both_write_paths(self):
        original = dict(day=3, start=780, end=840, campus='', building='')
        for weekly in (True, False):
            with self.subTest(weekly=weekly):
                payload = dict(account='alice', first=self.first, revision=0, slots=[original])
                if weekly:
                    payload['week'] = 1
                with patch.object(urp_service, 'verified_exam_slots', side_effect=[[], [(1,3,790,825,None)]]):
                    result = self.client.put('/api/study-plan', json=payload, headers={'X-Device-ID':'phone'})
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json['code'], 'EXAMS_UNVERIFIED')
                self.assertEqual(self.read()['revision'], 0)
                self.assertEqual(self.read()['slots'], [])

    def test_partial_minutes_and_recurring_plan_leave_originals_intact(self):
        schedule = self.exam_file.with_name('schedule.json')
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (schedule, self.exam_file)]
        for start, end, expected in [(580,616,(580,615)), (714,765,(715,765)),
                                     (755,781,(755,780)), (839,900,(840,900))]:
            data = self.submit(slots=[dict(day=1, start=start, end=end)]).json['data']
            self.assertEqual([(s['start'],s['end']) for s in data['slots']], [expected])
        slot = dict(day=1, start=500, end=1065)
        result = self.client.put('/api/study-plan', headers={'X-Device-ID':'phone'},
                                 json=dict(account='alice',first=self.first,revision=0,slots=[slot]))
        self.assertEqual(result.status_code, 200)
        self.assertEqual([(s['start'],s['end']) for s in self.read()['slots']], [(500,615),(715,780),(840,1065)])
        self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns) for p in (schedule, self.exam_file)])

    def test_missing_partial_or_expired_course_data_never_creates_an_open_day(self):
        path = self.exam_file.with_name('schedule.json')
        stale = json.dumps({'1':[self.course]}).encode()
        for data in (None, b'{}', b'{', b'{"1": [null]}',
                     json.dumps({'1':[self.course, dict(self.course, 星期='待定')]}).encode(),
                     stale):
            with self.subTest(raw=data):
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                if data == stale:
                    self.config['semester_cache_reset_at_ns'] = path.stat().st_mtime_ns+1
                    self.exam_file.touch()
                for result in (self.submit(), self.submit(True, slots=[dict(day=3, start=500, end=600)])):
                    self.assertEqual(result.status_code, 503)
                    self.assertEqual(result.json['code'], 'SCHEDULE_UNVERIFIED')
                self.assertEqual(self.read()['revision'], 0)
                self.assertFalse(self.read()['schedule_verified'])

    def test_no_personal_conflict_in_finder_even_if_another_room_is_free(self):
        course = dict(self.course, 校区='仙林校区', 教学楼='教B', 星期=3)
        (self.root/'users'/'other'/'schedule.json').write_text(json.dumps({'1':[course]}))
        for a,b in [(620,650), (780,815)]:
            result = self.find(start=a,end=b).json['data']['days'][0]
            self.assertEqual(result['choices'], [])
            self.assertIn('占用', result['reason'])
        daily = self.find(start=500,end=1065).json['data']['days']
        self.assertEqual([(d['start'],d['end']) for d in daily], [(500,615),(715,780),(840,1065)])
        self.assertTrue(all(d['choices'] for d in daily))

    def test_recheck_course_during_commit_and_after_confirmation(self):
        original = dict(day=3, start=620, end=705, campus='', building='')
        path = self.exam_file.with_name('schedule.json')
        changed = json.dumps({'1':[self.course, dict(self.course, 星期=3)]})
        from services import study_plan_service
        serialize = study_plan_service._serialize

        def publish(*args):
            path.write_text(changed)
            return serialize(*args)

        before = path.read_bytes()
        with patch.object(study_plan_service, '_serialize', side_effect=publish):
            response = self.submit(True, slots=[original])
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.read()['revision'], 0)
        path.write_bytes(before)
        self.assertEqual(self.submit(True, slots=[original]).status_code, 200)
        path.write_text(changed)
        self.assertEqual(self.read()['entries'], [])
        self.assertEqual(saved_study_entries('alice', self.config, 1, 1), [])
        self.assertEqual(self.read()['slots'], [original])
        self.assertEqual(path.read_text(), changed)

    def test_unverified_records_are_retained_but_not_displayed_or_exported(self):
        slot = dict(day=3, start=780, end=840, campus='', building='')
        self.assertEqual(self.submit(True, slots=[slot]).status_code, 200)
        for path in (self.exam_file,self.exam_file.with_name('schedule.json')):
            content = path.read_bytes()
            path.unlink()
            result = self.read()
            self.assertEqual(result['slots'], [slot])
            self.assertEqual(result['entries'], [])
            self.assertEqual(saved_study_entries('alice',self.config,1,25), [])
            self.refresh.assert_not_called()
            path.write_bytes(content)
            self.assertEqual(len(self.read()['entries']), 1)

    def test_course_and_exam_cut_only_busy_minutes_from_the_same_request(self):
        slot = dict(day=1, start=500, end=1065)
        expected = [(500,615), (715,780), (840,1065)]
        for response in (self.submit(slots=[slot]), self.submit(True, slots=[slot])):
            self.assertEqual(response.status_code, 200)
            data = response.json['data']
            self.assertEqual([(s['start'],s['end']) for s in data['slots']], expected)
            self.assertEqual([(s['start'],s['end']) for s in data['entries']], expected)
        self.assertEqual([(s['start'],s['end']) for s in self.read()['slots']], expected)
        self.assertEqual([(s['start'],s['end']) for s in saved_study_entries('alice',self.config,1,1)], expected)

    def test_partial_times_keep_real_room_and_omit_short_breaks(self):
        self.exam_file.write_text(json.dumps({'1': [
            dict(考试星期=1,考试时间='12:05-13:00'), dict(考试星期=1,考试时间='12:45-13:30')]}))
        slot = dict(day=1, start=500, end=1065, room='东 A 201')
        result = self.submit(True,slots=[slot])
        self.assertEqual(result.status_code,200)
        self.assertEqual([(s['start'], s['end'], s['room']) for s in result.json['data']['slots']],
                         [(500,615,'东 A 201'),(810,1065,'东 A 201')])

    def test_wholly_lost_replacement_does_not_delete_other_days_or_original(self):
        before = [dict(day=d, start=840, end=940, campus='', building='') for d in (1,3)]
        self.assertEqual(self.submit(True,slots=before).status_code,200)
        updated = [dict(before[0],start=780,end=830),before[1]]
        result = self.submit(True,revision=1,slots=updated)
        self.assertTrue(result.json['data']['not_saved'])
        self.assertEqual(self.read()['slots'],before)
        self.assertEqual(self.read()['revision'],1)

    def test_home_and_calendar_keep_both_sides_when_an_exam_appears(self):
        slot = dict(day=1, start=715, end=900)
        self.exam_file.write_text('{}')
        self.assertEqual(self.submit(True,slots=[slot]).status_code,200)
        self.exam_file.write_text(json.dumps({'1':[dict(考试星期=1, 课程='英语', 考试时间='13:00-14:00')]}))
        with patch.object(urp_service, 'datetime', wraps=datetime) as clock:
            for hour, minute, expected in [(12,45,'11:55-13:00'), (13,0,None), (14,0,'14:00-15:00')]:
                clock.now.return_value = datetime(2026,9,7,hour,minute,tzinfo=CHINA)
                stamp = clock.now.return_value.timestamp()
                os.utime(self.exam_file,(stamp,stamp))
                event = urp_service.get_urgent_event('alice')
                if expected:
                    self.assertEqual(event['current']['type'], 'study')
                    self.assertEqual(event['current']['time'],expected)
                else:
                    self.assertIsNone(event['current'])
                    self.assertEqual(event['current_exams'][0]['title'],'英语')
        self.exam_file.touch()
        export = self.client.get('/api/schedule',headers={'X-Device-ID':'laptop','X-Include-Study':'1'}).json['data']
        self.assertEqual([(e['start'],e['end']) for e in export['study_entries']],[(715,780),(840,900)])
        self.assertEqual(export['exams'][0]['course'],'英语')
