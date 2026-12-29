"""反馈分页。游标仅提供排序边界，学生可见范围始终由认证账号重新确定。"""
from collections import Counter
from datetime import datetime
import json
import sqlite3

from services.user_service import binding_is_current


PREVIEW = 3
MAX_PAGE = 50
POST_FIELDS = 'id, username, content, visibility, create_time'
REPLY_FIELDS = 'id, username, content, create_time'


class InvalidPage(ValueError):
    pass


def _start_snapshot(conn, *, write=False):
    # SQLite 默认不为 SELECT 开事务，让页内的计数、主帖和回复来自同一快照。
    if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')


def binding_current(conn, user, *, write=False):
    """在读取快照或取得写锁后核对设备，避免换绑前的请求继续读写旧账号。"""
    _start_snapshot(conn, write=write)
    return binding_is_current(conn, user, lock=write)


def _number(value, maximum):
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 1 <= int(value) <= maximum:
        raise InvalidPage
    return int(value)


def owner_match(conn, username, *, qualified=False):
    """保留账号索引条件，同时避免 MySQL 默认排序规则把大小写不同的账号合并。"""
    column = 'f.username' if qualified else 'username'
    if isinstance(conn, sqlite3.Connection):
        return f'({column} = ? COLLATE BINARY)', (username,)
    return f'({column} = ? AND BINARY {column} = BINARY ?)', (username, username)


def public_match(conn, *, qualified=False):
    column = 'f.visibility' if qualified else 'visibility'
    if isinstance(conn, sqlite3.Connection):
        return f"({column} = 'public' COLLATE BINARY)"
    return f"({column} = 'public' AND BINARY {column} = BINARY 'public')"


def _page(args):
    limit = _number(args.get('page_size', '20'), MAX_PAGE)
    raw = args.get('cursor')
    if raw is None:
        return limit, None
    if len(raw) > 512:
        raise InvalidPage
    try:
        parts = json.loads(raw)
    except ValueError:
        raise InvalidPage from None
    if not isinstance(parts, list):
        raise InvalidPage
    if (len(parts) not in (1, 2)
            or not all(isinstance(s, str) and all(not 0xD800 <= ord(c) <= 0xDFFF for c in s)
                       for s in parts[:-1])
            or type(parts[-1]) is not int or not 1 <= parts[-1] < 2**63):
        raise InvalidPage
    return limit, tuple(parts)


def _next(keys, limit):
    if len(keys) <= limit:
        return None
    key = keys[limit - 1]
    token = json.dumps(key, separators=(',', ':'))
    # 异常长的旧时间戳不放入 URL。下一页按授权范围重新解析该帖的排序键。
    return token if len(token) <= 512 else json.dumps((key[-1],))


def _previews(conn, posts):
    """短讨论直接批量读取，长讨论在各自的索引范围内取末尾三条。"""
    rows = {p['id']: p for p in posts if p['reply_count']}
    if not rows:
        return
    short = {i: p['reply_count'] for i, p in rows.items() if p['reply_count'] <= PREVIEW}
    if short:
        batch = conn.execute(f"""
            SELECT feedback_id, {REPLY_FIELDS} FROM feedback_replies WHERE feedback_id IN (
                {','.join('?' for _ in short)})
            ORDER BY create_time, id LIMIT ?
        """, (*short, sum(short.values()) + 1)).fetchall()
        # READ COMMITTED 下两次查询之间可能有人追问，条数变化时退回逐帖限量。
        if Counter(r['feedback_id'] for r in batch) == short:
            for reply in batch:
                item = dict(reply)
                rows[item.pop('feedback_id')]['replies'].append(item)
            for i in short:
                del rows[i]
            if not rows:
                return

    part = f"""SELECT * FROM (
        SELECT feedback_id, {REPLY_FIELDS} FROM feedback_replies WHERE feedback_id = ?
        ORDER BY create_time DESC, id DESC LIMIT {PREVIEW}
    ) recent"""
    sql = ' UNION ALL '.join([part] * len(rows)) + ' ORDER BY create_time, id'
    for reply in conn.execute(sql, tuple(rows)):
        item = dict(reply)
        rows[item.pop('feedback_id')]['replies'].append(item)


def student_page(conn, args, username, *, include_summary=False):
    limit, cursor = _page(args)
    scope = args.get('scope')
    if scope not in (None, 'mine', 'public') or (cursor and not scope):
        raise InvalidPage
    _start_snapshot(conn)
    result = {'pages': {}}
    # 两组只在首屏一起获取，后续互不重读。
    own, params = owner_match(conn, username)
    for name, key, where in [('mine', 'my_feedbacks', own),
                             ('public', 'public_feedbacks', f'{public_match(conn)} AND NOT {own}')]:
        if scope and scope != name:
            continue
        if cursor and len(cursor) == 1:
            row = conn.execute(f'SELECT create_time FROM feedbacks WHERE {where} AND id = ?',
                               (*params, cursor[0])).fetchone()
            if row is None:
                raise InvalidPage
            cursor = (row['create_time'], cursor[0])
        total = conn.execute(f'SELECT COUNT(*) AS n FROM feedbacks WHERE {where}', params).fetchone()['n']
        boundary = 'AND (create_time, id) < (?, ?)' if cursor else ''
        rows = conn.execute(f"""
            SELECT {POST_FIELDS},
                   (SELECT COUNT(*) FROM feedback_replies r WHERE r.feedback_id = f.id) AS reply_count
            FROM feedbacks f WHERE {where} {boundary} ORDER BY create_time DESC, id DESC LIMIT ?
        """, (*params, *(cursor or ()), limit + 1)).fetchall()
        result['pages'][name] = {'total': total, 'next': _next([(r['create_time'], r['id']) for r in rows], limit)}
        result[key] = [dict(row, is_own=name == 'mine', replies=[]) for row in rows[:limit]]
    _previews(conn, result.get('my_feedbacks', []) + result.get('public_feedbacks', []))
    if include_summary:
        result['feedback_summary'] = unread_summary(conn, username)
    return result


def _lock_thread(conn, feedback_id):
    # 回复与删帖按主帖串行，避免主帖删除后新增孤立的回复或提醒。
    if not 1 <= feedback_id < 2**63:
        return None
    sqlite = isinstance(conn, sqlite3.Connection)
    _start_snapshot(conn, write=True)
    suffix = '' if sqlite else ' FOR UPDATE'
    return conn.execute('SELECT username, visibility FROM feedbacks WHERE id = ?' + suffix,
                        (feedback_id,)).fetchone()


def save_reply(conn, feedback_id, content, *, user):
    """user 由学生端的绑定装饰器注入，管理员端通过鉴权后传入 None。"""
    post = _lock_thread(conn, feedback_id)
    if not post:
        return '反馈不存在'
    own = user is not None and user['username'] == post['username']
    if user is not None and not own and post['visibility'] != 'public':
        return '无权回复此反馈'
    device, name = ('admin', '管理员') if user is None else (user['device_id'], user['username'])
    cursor = conn.execute('''
        INSERT INTO feedback_replies (feedback_id, device_id, username, content, create_time)
        VALUES (?, ?, ?, ?, ?)
    ''', (feedback_id, device, name, content, datetime.now().isoformat()))
    if not own:
        conn.execute('INSERT INTO feedback_unread_replies (feedback_id, reply_id) VALUES (?, ?)',
                     (feedback_id, cursor.lastrowid))
    return None


def unread_summary(conn, username):
    own, params = owner_match(conn, username, qualified=True)
    row = conn.execute(f'''
        SELECT COUNT(*) AS n, MAX(u.reply_id) AS latest
        FROM feedbacks f JOIN feedback_unread_replies u ON u.feedback_id = f.id
        WHERE {own}
    ''', params).fetchone()
    return {'success': True, 'account': username, 'unread_count': row['n'], 'latest_reply_id': row['latest'] or 0}


def unread_reply(conn, username):
    """按回复定位，不依赖主帖页码和最近三层的预览。读取本身不确认已读。"""
    _start_snapshot(conn)
    summary = unread_summary(conn, username)
    result = {'feedback_summary': summary, 'feedback': None, 'reply': None}
    if not summary['unread_count']:
        return result
    own, params = owner_match(conn, username, qualified=True)
    row = conn.execute(f'''
        SELECT f.id, f.username, f.content, f.visibility, f.create_time,
               (SELECT COUNT(*) FROM feedback_replies r WHERE r.feedback_id = f.id) AS reply_count,
               a.id AS answer_id, a.username AS author, a.content AS answer, a.create_time AS answered
        FROM feedbacks f JOIN feedback_replies a ON a.feedback_id = f.id
        WHERE a.id = ? AND {own}
    ''', (summary['latest_reply_id'], *params)).fetchone()
    if row is not None:
        post = {key: row[key] for key in ('id', 'username', 'content', 'visibility', 'create_time', 'reply_count')}
        post.update(is_own=True, replies=[])
        _previews(conn, [post])
        result.update(feedback=post, reply={'id': row['answer_id'], 'username': row['author'],
                                          'content': row['answer'], 'create_time': row['answered']})
    return result


def mark_reply_read(conn, username, feedback_id, reply_id):
    post = _lock_thread(conn, feedback_id)
    if not post or post['username'] != username:
        return None
    # 只确认实际展示的这一条。设备间重复回执幂等，晚到的回执不能清掉其他楼层。
    conn.execute('DELETE FROM feedback_unread_replies WHERE feedback_id = ? AND reply_id = ?',
                 (feedback_id, reply_id))
    return unread_summary(conn, username)


def reply_page(conn, args, feedback_id, *, user):
    limit = _number(args.get('page_size', '20'), MAX_PAGE)
    before = _number(args['before'], 2**63 - 1) if 'before' in args else None
    if feedback_id >= 2**63:
        return None
    _start_snapshot(conn)
    post = conn.execute('SELECT username, visibility FROM feedbacks WHERE id = ?', (feedback_id,)).fetchone()
    if not post or (post['username'] != user['username'] and post['visibility'] != 'public'):
        return None
    where, params = 'feedback_id = ?', (feedback_id,)
    if before:
        row = conn.execute('SELECT create_time FROM feedback_replies WHERE feedback_id = ? AND id = ?',
                           (feedback_id, before)).fetchone()
        if not row:
            raise InvalidPage
        where += ' AND (create_time, id) < (?, ?)'
        params += (row['create_time'], before)
    count = conn.execute(f'SELECT COUNT(*) AS n FROM feedback_replies WHERE {where}', params).fetchone()['n']
    rows = conn.execute(f"""SELECT {REPLY_FIELDS} FROM feedback_replies WHERE {where}
                            ORDER BY create_time DESC, id DESC LIMIT ?""", (*params, limit)).fetchall()
    return {'replies': [dict(r) for r in reversed(rows)], 'reply_count': count}
