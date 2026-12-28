"""网页与单机 Word 转换进程共用的短期文件队列。只依赖 Python 标准库。

每份任务对应一个私有文件，内容依次为带格式前缀的原文、运行标记、PDF 或错误码。
所有读写在同一进程间锁下进行，原子替换时同时回收上一状态的数据。转换在锁外执行。
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time


ROOT = Path('/var/lib/urp-lab-word')
SOCKET_PATH = Path('/run/urp-lab-word.sock')
MAX_BYTES = 20 * 1024 * 1024
MAX_ACTIVE = 6
MAX_STORED = 30
RESULT_TTL = 120
QUEUE_TTL = 420
WORKER_TIMEOUT = 90
JOB_NAME = re.compile(r'[0-9a-f]{64}\.[0-9a-f]{64}\.[0-9a-f]{32}')
DOC = b'doc '
DOCX = b'docx'
BUSY = b'busy'
CANCELLED = b'gone'
ACTIVE_TTLS = {DOC: QUEUE_TTL, DOCX: QUEUE_TTL, BUSY: WORKER_TIMEOUT, CANCELLED: WORKER_TIMEOUT}
NOT_FOUND = '转换任务不存在或已过期，请重新选择文档'
UNAVAILABLE = 'Word 转换服务暂不可用，请稍后重试或自行导出 PDF'
ERRORS = {
    b'!invalid': (422, '无法转换。请检查文档是否损坏或加密，移除宏和外链图片等外部引用，或自行导出 PDF'),
    b'!large': (422, '转换后的 PDF 超过 20 MB，请压缩图片后重试'),
    b'!timeout': (504, 'Word 转换超时，请精简文档或自行导出 PDF'),
    b'!unavailable': (503, UNAVAILABLE),
}


class ConversionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _digest(value):
    return hashlib.sha256(json.dumps(value, default=str).encode()).hexdigest()


def _path(owner, task_id):
    return ROOT / f'{_digest(owner[0])}.{_digest(owner)}.{task_id}'


def _worker_available():
    import fcntl
    if not SOCKET_PATH.is_socket():
        return False
    with (ROOT / '.worker').open('rb') as marker:
        try:
            fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            # 进程仍持有排他锁，另检查心跳，防止卡死时继续接收文档。
            return time.time() - os.fstat(marker.fileno()).st_mtime <= WORKER_TIMEOUT
    return False


def replace(path, header, stream=None):
    """只可在 locked_jobs 中调用。所有写入共享一个受锁保护的暂存名。"""
    temp = ROOT / '.part'
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
            out.write(header)
            if stream is not None:
                shutil.copyfileobj(stream, out)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def locked_jobs():
    try:
        import fcntl
        with (ROOT / '.lock').open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (ROOT / '.part').unlink(missing_ok=True)  # 上一次写入途中断电或退出
            now = time.time()
            jobs = {}
            for path in ROOT.iterdir():
                if not JOB_NAME.fullmatch(path.name):
                    continue
                with path.open('rb') as fp:
                    tag = fp.read(4)
                    if tag.startswith(b'!'):
                        tag += fp.read(32)
                age = now - path.stat().st_mtime
                if age > ACTIVE_TTLS.get(tag, RESULT_TTL):
                    if tag not in (DOC, DOCX, BUSY):
                        path.unlink()
                        continue
                    tag = b'!timeout'
                    replace(path, tag)
                jobs[path] = tag
            yield jobs
    except (OSError, ImportError) as exc:
        raise ConversionError(503, UNAVAILABLE) from exc


def enqueue(owner, filename, stream):
    size = stream.seek(0, os.SEEK_END)
    if size > MAX_BYTES:
        raise ConversionError(413, 'Word 文档大小不能超过 20 MB')
    stream.seek(0)
    magic = stream.read(8)
    stream.seek(0)
    if filename.lower().endswith('.docx') and magic.startswith(b'PK\x03\x04'):
        tag = DOCX
    elif filename.lower().endswith('.doc') and magic == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
        tag = DOC
    else:
        raise ConversionError(400, '请选择有效的 .doc 或 .docx 文档')
    with locked_jobs() as jobs:
        if not _worker_available():
            raise ConversionError(503, UNAVAILABLE)
        active = [p for p, state in jobs.items() if state in ACTIVE_TTLS]
        account = _digest(owner[0]) + '.'
        if any(p.name.startswith(account) and jobs[p] != CANCELLED for p in active):
            raise ConversionError(409, '已有 Word 文档正在转换，请稍后再试')
        if len(active) >= MAX_ACTIVE or len(jobs) >= MAX_STORED:
            raise ConversionError(429, 'Word 转换排队人数较多，请稍后再试')
        task_id = secrets.token_hex(16)
        replace(_path(owner, task_id), tag, stream)
        return task_id


def get_task(owner, task_id, *, cancel=False):
    if not re.fullmatch(r'[0-9a-f]{32}', task_id):
        raise ConversionError(404, NOT_FOUND)
    with locked_jobs() as jobs:
        path = _path(owner, task_id)
        tag = jobs.get(path)
        if tag in (None, CANCELLED):
            raise ConversionError(404, NOT_FOUND)
        if cancel:
            if tag == BUSY:
                # 已发给隔离进程的转换仍占用一个全局名额，但允许用户立即更换文档。
                replace(path, CANCELLED)
            else:
                path.unlink()
            return 'cancelled', None
        if tag in (DOC, DOCX, BUSY):
            return ('converting' if tag == BUSY else 'queued'), None
        if tag == b'%PDF':
            # 已打开的文件描述符在 DELETE 或超时清理后仍可安全传完。
            return 'ready', path.open('rb')
        raise ConversionError(*ERRORS.get(tag, ERRORS[b'!unavailable']))
