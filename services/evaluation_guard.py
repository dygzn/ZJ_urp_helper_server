"""同一账号的评教锁内使用。只保留短期问卷摘要、写入时间及回执标志。"""
import json
import time

from services import course_write_guard as guard


REPLAY_WINDOW = 60


class EvaluationReceipts:
    def __init__(self, username):
        self.account = guard._digest(username)
        self.path = guard.STATE_DIR / ('evaluation-' + self.account + '.json')
        try:
            records = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            records = {}
        cutoff = time.time() - REPLAY_WINDOW
        self.records = {key: row for key, row in records.items() if row['at'] > cutoff}

    def _key(self, identity):
        return guard._digest([self.account, identity])

    def check(self, identity):
        previous = self.records.get(self._key(identity))
        if previous is None:
            return None
        if previous['confirmed']:
            return '该问卷刚刚已提交，请稍后重新查询待评课程。'
        return '上次提交结果尚未确认，请稍后重新查询待评课程，避免重复提交。'

    def begin(self, identity):
        # 只在已取得有效问卷、即将发送写请求时记录。读取过期可以正常重登续办。
        guard.check_write_binding()
        self.records[self._key(identity)] = {'at': time.time(), 'confirmed': False}
        guard._save(self.path, self.records)

    def finish(self, identity, confirmed):
        key = self._key(identity)
        if key in self.records:
            # 从得到回执或超时起重新计时，不能让上游等待缩短去重窗口。
            self.records[key] = {'at': time.time(), 'confirmed': confirmed}
            guard._save(self.path, self.records)
