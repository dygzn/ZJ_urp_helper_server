"""本地基准共用的临时 MySQL 测试库，始终使用指定的 Unix 套接字。"""
from contextlib import contextmanager
from pathlib import Path
import tempfile
from unittest.mock import patch
import uuid


@contextmanager
def mysql_database(socket, user, *, pool_size=1):
    """只对无 TCP 的本地临时私有实例创建本次随机测试库。"""
    import database
    import pymysql
    from services import mysql_pool

    socket = socket.resolve()
    if not socket.is_socket() or not any(socket.is_relative_to(root.resolve())
                                         for root in (Path('/tmp'), Path(tempfile.gettempdir()))):
        raise ValueError('仅支持临时目录下的本机专用测试实例套接字')
    name = 'urp_bench_' + uuid.uuid4().hex
    original = pymysql.connect

    def connect(**options):
        # init_db 可能先尝试无数据库的初始化连接，同样只能落到本轮测试库。
        if options.setdefault('database', name) != name or options.get('host') != 'localhost':
            raise ValueError('拒绝连接非测试数据库')
        return original(**options, unix_socket=str(socket))

    config = {'database': {'type': 'mysql', 'mysql': {'database': name, 'host': 'localhost', 'user': user}}}
    pool = mysql_pool.MySQLPool(pool_size)
    with original(unix_socket=str(socket), user=user, autocommit=True) as admin, admin.cursor() as cursor:
        cursor.execute('SELECT @@skip_networking, @@datadir, VERSION()')
        local, directory, version = cursor.fetchone()
        if not local or not Path(directory).resolve().is_relative_to(socket.parent):
            raise ValueError('仅限关闭 TCP 且数据目录位于套接字同目录下的临时实例')
        cursor.execute(f'CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci')
        try:
            with patch.object(mysql_pool, 'pool', pool), patch.object(pymysql, 'connect', connect), \
                    patch.object(database, 'get_config', lambda: config):
                yield version
        finally:
            pool.drain()
            cursor.execute(f'DROP DATABASE `{name}`')
