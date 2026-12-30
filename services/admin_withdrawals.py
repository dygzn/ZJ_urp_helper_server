"""管理员提现列表。游标只标记本轮边界，金额始终使用本次读取的完整账目。"""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
from typing import NamedTuple

from services.member_service import _money, _money_string, member_now
from services.stats_rollup import batches


_FIELDS = 'id, username, real_name, alipay_account, amount, status, create_time, review_time'
_STATUSES = ('all', 'pending', 'approved', 'rejected')
_MAX_PAGE = 50
_MOVED = "status != 'pending' AND review_time > ? AND review_time <= ?"


class InvalidWithdrawalPage(ValueError):
    pass


class _Cursor(NamedTuple):
    status: str
    upper: int
    pending: int
    opened: str
    in_history: bool = False
    after_id: int = 0

    def encode(self):
        return json.dumps(self, separators=(',', ':'))


def _parse(args):
    keys = ('status', 'page_size', 'cursor')
    if not any(key in args for key in keys):
        return 'all', None, None
    if any(len(args.getlist(key)) > 1 for key in keys):
        raise InvalidWithdrawalPage
    status = args.get('status', 'all')
    size = args.get('page_size', '20')
    if (status not in _STATUSES or len(size) > 2 or not size.isascii() or not size.isdecimal()
            or not 1 <= int(size) <= _MAX_PAGE):
        raise InvalidWithdrawalPage
    cursor = None
    if 'cursor' in args:
        raw = args['cursor']
        if len(raw) > 256:
            raise InvalidWithdrawalPage
        try:
            parts = json.loads(raw)
            if not isinstance(parts, list):
                raise InvalidWithdrawalPage
            cursor = _Cursor(*parts)
            if (cursor.status != status or type(cursor.in_history) is not bool
                    or any(type(n) is not int or not 0 <= n <= cursor.upper < 2**63
                           for n in (cursor.upper, cursor.pending, cursor.after_id))
                    or (cursor.in_history and (status == 'pending' or not cursor.after_id))
                    or (not cursor.in_history and cursor.after_id and status in ('approved', 'rejected'))
                    or (status != 'all' and (cursor.pending or cursor.opened != ''))
                    or (status == 'all' and datetime.fromisoformat(cursor.opened).isoformat() != cursor.opened)
                    or cursor.encode() != raw):
                raise InvalidWithdrawalPage
        except (TypeError, ValueError, OverflowError):
            raise InvalidWithdrawalPage from None
    return status, int(size), cursor


def _balances(conn, rows):
    # 按账号批查完整历史。金额为文本，沿用原有逐笔 Decimal 取整，避免 SQL SUM 的浮点偏差。
    zero = _money('0')
    earned = dict.fromkeys((r['username'] for r in rows), zero)
    withdrawn = dict.fromkeys(earned, zero)
    for names in batches(earned):
        selected = set(names)
        placeholders = ','.join('?' for _ in names)
        sql = f"""
            SELECT username, amount, 0 AS occupied FROM invitation_earnings WHERE username IN ({placeholders})
            UNION ALL
            SELECT username, amount, 0 FROM invitation_milestone_rewards WHERE username IN ({placeholders})
            UNION ALL
            SELECT username, amount, 1 FROM withdrawals WHERE username IN ({placeholders}) AND status != 'rejected'
        """
        amounts = (closing(conn.execute(sql, names * 3)) if isinstance(conn, sqlite3.Connection)
                   else conn.stream(sql, names * 3))
        with amounts as records:
            for record in records:
                # 默认 MySQL 排序规则可能匹配到大小写不同的其他账号，按原始账号精确归属。
                username = record['username']
                if username in selected:
                    totals = withdrawn if record['occupied'] else earned
                    totals[username] += _money(record['amount'])
    result = []
    for row in rows:
        name = row['username']
        result.append(dict(row, earned=_money_string(earned[name]), withdrawn=_money_string(withdrawn[name]),
                           available_after=_money_string(max(earned[name] - withdrawn[name], zero))))
    return result


def _window(conn, status, cursor):
    """全部列表按本轮开始时的待审/已审分组。单状态列表则直接使用当前状态。"""
    upper = cursor.upper if cursor else conn.execute('SELECT MAX(id) AS n FROM withdrawals').fetchone()['n'] or 0
    where = ' WHERE id <= ?' if cursor else ''
    params = (upper,) if cursor else ()
    if status != 'all':
        where += (' AND ' if where else ' WHERE ') + 'status = ?'
        total = conn.execute('SELECT COUNT(*) AS n FROM withdrawals' + where, (*params, status)).fetchone()['n']
        return cursor or _Cursor(status, upper, 0, ''), total, None

    total = conn.execute('SELECT COUNT(*) AS n FROM withdrawals' + where, params).fetchone()['n']
    pending = conn.execute("SELECT COUNT(*) AS n FROM withdrawals WHERE status = 'pending' AND id <= ?",
                           (upper,)).fetchone()['n']
    if not cursor:
        # SQLite BEGIN 到首次读取之间仍可有审核提交。锁定读快照后才记时间，避免把快照内
        # 的已审记录误算作后续审核，与取时较早、延迟提交的另一笔审核相互抵消。
        return _Cursor(status, upper, pending, member_now().isoformat()), total, None
    if cursor.pending == pending:
        return cursor, total, None

    # 审核只允许从 pending 单向流出。仅在发生变动时按审核时间找出迁移的申请；
    # 多笔审核可共用同一时间。旧数据时间格式异常或时钟偏移导致边界不可靠时要求刷新。
    period = (cursor.opened, member_now().isoformat())
    moved = conn.execute(f"SELECT COUNT(*) AS n FROM withdrawals WHERE {_MOVED} AND id <= ?",
                         (*period, upper)).fetchone()['n']
    if pending + moved != cursor.pending:
        raise InvalidWithdrawalPage
    return cursor, total, period


def _rows(conn, cursor, limit, period):
    boundary = ()
    if cursor.after_id:
        anchor = conn.execute('SELECT create_time FROM withdrawals WHERE id = ?', (cursor.after_id,)).fetchone()
        if anchor is None:
            raise InvalidWithdrawalPage
        boundary = (anchor['create_time'], cursor.after_id)

    def fetch(where, params, *, history=False, remaining=limit + 1):
        order, comparison = ('DESC', '<') if history else ('ASC', '>')
        if boundary and history == cursor.in_history:
            where += f' AND (create_time, id) {comparison} (?, ?)'
            params += boundary
        # id 上界只作过滤。SQLite 否则优先选旧 (status, rowid) 索引，再对所有匹配申请排序。
        return conn.execute(f"""SELECT {_FIELDS} FROM withdrawals WHERE +id <= ? AND {where}
                                ORDER BY create_time {order}, id {order} LIMIT ?""",
                            (cursor.upper, *params, remaining)).fetchall()

    rows = []
    if cursor.status in ('all', 'pending') and not cursor.in_history:
        rows.extend(fetch("status = 'pending'", ()))
        if period:
            rows.extend(fetch(_MOVED, period))
            rows = sorted(rows, key=lambda r: (r['create_time'], r['id']))[:limit + 1]
    pending_count = len(rows)
    if len(rows) <= limit and cursor.status != 'pending':
        if cursor.status == 'all':
            where = "(status != 'pending' OR status IS NULL)"
            if period:
                where += f" AND (review_time IS NULL OR status IS NULL OR NOT ({_MOVED}))"
            params = period or ()
        else:
            where, params = 'status = ?', (cursor.status,)
        rows.extend(fetch(where, params, history=True, remaining=limit + 1 - len(rows)))
    next_page = None
    if len(rows) > limit:
        next_page = cursor._replace(in_history=pending_count < limit, after_id=rows[limit - 1]['id']).encode()
    return rows[:limit], next_page


def withdrawal_page(conn, args):
    status, limit, cursor = _parse(args)
    if isinstance(conn, sqlite3.Connection):
        if not conn.in_transaction:
            conn.execute('BEGIN')
    else:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        conn.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')

    if limit is None:
        # 无分页参数的旧客户端仍需要一次读完全部记录。
        rows = list(conn.execute(f"""SELECT {_FIELDS} FROM withdrawals WHERE status = 'pending'
                                     ORDER BY create_time, id""").fetchall())
        rows.extend(conn.execute(f"""SELECT {_FIELDS} FROM withdrawals WHERE status != 'pending' OR status IS NULL
                                     ORDER BY create_time DESC, id DESC""").fetchall())
        return {'data': _balances(conn, rows)}
    cursor, total, period = _window(conn, status, cursor)
    rows, next_page = _rows(conn, cursor, limit, period)
    return {'data': _balances(conn, rows), 'next': next_page, 'cursor': cursor.encode(),
            'total': total, 'page_size': limit}
