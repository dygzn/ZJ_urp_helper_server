"""通过 systemd 管理的独立单进程队列。此进程不加载 Flask、账号配置或业务数据库。"""
from contextlib import contextmanager
import socket
import time

from . import lab_word_queue as queue


def convert(payload):
    """仅向本机隔离转换服务发送格式及文档内容，不传递路径、文件名或用户身份。"""
    deadline = time.monotonic() + 75
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(queue.SOCKET_PATH))
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)
            data = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b'!timeout'
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > queue.MAX_BYTES:
                    return b'!large'
    except TimeoutError:
        return b'!timeout'
    except OSError:
        return b'!unavailable'
    if data.startswith(b'%PDF-') and data[-1024:].rstrip().endswith(b'%%EOF'):
        return data
    if len(data) <= 32 and bytes(data) in queue.ERRORS:
        return bytes(data)
    return b'!unavailable'


def process_one():
    with queue.locked_jobs() as jobs:
        waiting = [p for p, tag in jobs.items() if tag in (queue.DOC, queue.DOCX)]
        if not waiting:
            return False
        path = min(waiting, key=lambda p: p.stat().st_mtime_ns)
        payload = path.read_bytes()
        queue.replace(path, queue.BUSY)

    result = convert(payload)
    with queue.locked_jobs() as jobs:
        if jobs.get(path) == queue.BUSY:
            queue.replace(path, result)
        elif jobs.get(path) == queue.CANCELLED:
            path.unlink()
    return True


@contextmanager
def worker_lock():
    """持有进程锁直到退出，重启时结束意外中断的任务，不重试已移除的原文。"""
    import fcntl
    marker = queue.ROOT / '.worker'
    with marker.open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with queue.locked_jobs() as jobs:
            for path, tag in jobs.items():
                if tag == queue.BUSY:
                    queue.replace(path, b'!unavailable')
                elif tag == queue.CANCELLED:
                    path.unlink()
        yield marker


def main():
    with worker_lock() as marker:
        heartbeat = 0
        while True:
            if time.monotonic() >= heartbeat:
                marker.touch()
                heartbeat = time.monotonic() + 5
            if not process_one():
                time.sleep(0.5)


if __name__ == '__main__':
    main()
