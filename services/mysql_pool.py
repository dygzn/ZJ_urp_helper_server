"""同进程的有界 PyMySQL 连接池。只在执行本次业务之前替换失效连接。"""
from contextlib import contextmanager
import logging
import os
import threading
import time


# PyMySQL 1.1.1 无公开的 reset_session。服务器不支持该协议时关闭连接，继续走新连接。
_RESET_CONNECTION = 0x1F


def _close(raw):
    try:
        raw.close()
    except Exception:
        # 断线的连接也要释放池名额，不能把清理异常覆盖到已提交的事务上。
        pass


def _reset(raw):
    # 清除会话变量、临时表、锁以及事务状态。字符集和自动提交必须与新建时相同。
    raw._execute_command(_RESET_CONNECTION, b'')
    raw._read_ok_packet()
    raw.query('SET NAMES utf8mb4, autocommit=0')
    if raw.get_autocommit() or raw.charset != 'utf8mb4':
        raise RuntimeError('MySQL 会话配置未恢复')


class MySQLPool:
    def __init__(self, size, wait_seconds=3, idle_seconds=60):
        self.size = size
        self.wait_seconds = wait_seconds
        self.idle_seconds = idle_seconds
        self.pid = os.getpid()
        self.condition = threading.Condition()
        self._key = None
        self._idle = []
        # 空闲、借出、正在建立和正在关闭的物理连接都占名额。
        self._total = 0

    @property
    def configured(self):
        return self._key is not None

    def _discard(self, raw):
        if raw is not None:
            _close(raw)
        with self.condition:
            self._total -= 1
            self.condition.notify()

    def drain(self):
        if self.pid != os.getpid():
            return
        with self.condition:
            self._key = None
            idle, self._idle = self._idle, []
        for _, raw in idle:
            self._discard(raw)

    def _take(self, key, create):
        deadline = time.monotonic() + self.wait_seconds
        while True:
            with self.condition:
                if not self.condition.wait_for(lambda: self._idle or self._total < self.size,
                                               deadline - time.monotonic()):
                    raise TimeoutError('MySQL 连接池繁忙，请稍后重试')
                stale = []
                if self._key != key:
                    self._key = key
                    stale, self._idle = self._idle, []
                cutoff = time.monotonic() - self.idle_seconds
                while self._idle and self._idle[0][0] < cutoff:
                    stale.append(self._idle.pop(0))
                if not stale:
                    if self._idle:
                        raw = self._idle.pop()[1]
                    else:
                        self._total += 1
                        raw = None
                    break
            # 网络 I/O 不持有池锁。名额在旧连接关闭后才交给其它等待者。
            for _, old in stale:
                self._discard(old)
        try:
            if raw is not None:
                try:
                    # 重置协议不会还原 USE。选择原库也验证了空闲期间连接仍在线。
                    raw.select_db(key[2])
                    return raw
                except Exception:
                    _close(raw)
                    raw = None
            return create()
        except BaseException:
            self._discard(raw)
            raise

    def _release(self, key, raw):
        with self.condition:
            if key == self._key:
                self._idle.append((time.monotonic(), raw))
                self.condition.notify()
                return
        self._discard(raw)

    @contextmanager
    def connection(self, mysql, create):
        if self.pid != os.getpid():
            raise RuntimeError('不能跨进程借用 MySQL 连接')
        key = (mysql['host'].strip(), mysql['port'], mysql['database'].strip(),
               mysql['user'].strip(), mysql.get('password') or '')
        raw = self._take(key, create)
        reusable = False
        try:
            yield raw
            try:
                _reset(raw)
                reusable = True
            except Exception:
                # 提交已经成功。丢弃即可，绝不能重新执行 SQL 或向调用方报告提交失败。
                pass
        finally:
            if self.pid == os.getpid():
                if reusable:
                    self._release(key, raw)
                else:
                    self._discard(raw)


def _new_pool():
    try:
        size = int(os.environ.get('URP_MYSQL_POOL_SIZE', '').strip() or '8')
        if size < 0:
            raise ValueError
    except ValueError:
        logging.getLogger(__name__).warning('URP_MYSQL_POOL_SIZE 无效，已退回逐事务建连')
        size = 0
    return MySQLPool(size)


pool = _new_pool()
_worker_pools = {}


def current_pool():
    """某些宿主直接从 C 层 fork，不一定执行 Python 注册的 after_in_child。"""
    global pool
    pid = os.getpid()
    if pool.pid != pid:
        # 不能获取继承的锁或调用旧连接的 close。首批并发请求用同一个新池。
        pool = _worker_pools.setdefault(pid, _new_pool())
    return pool


def _after_fork():
    # 不向父进程仍在使用的连接发送 COM_QUIT，也不继承其它线程可能持有的锁。
    global pool
    _worker_pools.clear()
    pool = _new_pool()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork)
