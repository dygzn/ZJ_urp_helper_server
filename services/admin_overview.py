"""管理首页只读汇总。缺失的统计保留为 None，不用下单时间或估计值补齐。"""
from collections import Counter
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from functools import lru_cache
from itertools import chain, groupby
import logging

from services import chat_service, paper_service, urp_routing_store
from services.stats_rollup import stats_snapshot, table_blocks
from services.config_service import get_urp_routing
from services.member_service import _payment_amount, beijing_datetime


logger = logging.getLogger(__name__)


def _optional(reader, *args):
    """各表可独立迁移或短暂不可读，失败时只隐藏该区，日志不记录异常原文。"""
    try:
        return reader(*args)
    except Exception as error:
        logger.warning('管理概览统计 %s 暂不可用（%s）', reader.__name__, type(error).__name__)
        return None


def feedback_needs_reply(feedback, replies):
    """只比较发帖账号与管理员发言。原帖排在同时刻的回复之前。"""
    latest = (beijing_datetime(feedback['create_time']), 0)
    pending = True
    for reply in replies:
        admin = reply['device_id'] == 'admin' and reply['username'] == '管理员'
        if not admin and reply['username'] != feedback['username']:
            continue
        position = (beijing_datetime(reply['create_time']), reply['id'])
        if latest[0] is None or position[0] is None:
            return None
        if position > latest:
            latest = position
            pending = not admin
    return pending


def _feedback(conn):
    rows = conn.execute("""
        SELECT f.id AS thread_id, f.username AS owner_name, f.create_time AS opened,
               r.id, r.username, r.device_id, r.create_time
        FROM feedbacks f LEFT JOIN feedback_replies r ON r.feedback_id = f.id
            AND (r.username = f.username OR (r.device_id = 'admin' AND r.username = '管理员'))
        ORDER BY f.id
    """)
    total = 0
    for _, group in groupby(rows, key=lambda row: row['thread_id']):
        first = next(group)
        post = {'username': first['owner_name'], 'create_time': first['opened']}
        replies = chain((first,), group) if first['id'] is not None else ()
        pending = feedback_needs_reply(post, replies)
        if pending is None:
            return None
        total += pending
    return total


def _amount(value):
    try:
        return _payment_amount(value)
    except ValueError:
        # 金额坏行不影响笔数，但对应总金额和均价无法确定。
        return None


def _money(value):
    return format(value, '.2f') if value is not None else None


def _withdrawals(conn):
    count, amount = 0, Decimal(0)
    for row in conn.execute("SELECT amount FROM withdrawals WHERE status = 'pending'"):
        count += 1
        value = _amount(row['amount'])
        amount = amount + value if amount is not None and value is not None else None
    return count, _money(amount)


def _moderation_tasks(conn):
    """概览一次取回内容待办数。单个模块尚未迁移时仍显示其余模块。"""
    chat_count = """(SELECT COUNT(*) FROM chat_reports r JOIN chat_messages m ON m.id = r.message_id
                     WHERE m.room_id = ? AND r.status = 'pending') AS reports"""
    try:
        row = conn.execute(f'SELECT {chat_count}, {paper_service.QUEUE_COUNTS}',
                           (chat_service.ROOM,)).fetchone()
        return row['reports'], row['pending_count'], row['reported_count']
    except Exception:
        chat = _optional(conn.execute, 'SELECT ' + chat_count, (chat_service.ROOM,))
        papers = _optional(conn.execute, 'SELECT ' + paper_service.QUEUE_COUNTS)
        counts = papers.fetchone() if papers else {'pending_count': None, 'reported_count': None}
        return chat.fetchone()['reports'] if chat else None, counts['pending_count'], counts['reported_count']


def _add_amount(totals, key, value):
    previous = totals.get(key, Decimal(0))
    totals[key] = previous + value if previous is not None and value is not None else None


@lru_cache(maxsize=128)
def _cost_block(rows, earliest, today):
    """只汇总已结束的记账日。当天和未来的记录仍以本次快照的精确时间判断。"""
    closed, current, undated = {}, [], 0
    for raw_time, amount in rows:
        at = beijing_datetime(raw_time)
        if at is None:
            undated += 1
        elif at >= earliest:
            value = Decimal(0) if str(amount) in ('0', '0.0', '0.00') else _amount(amount)
            if at < today:
                _add_amount(closed, at.date(), value)
            else:
                current.append((at, value))
    return closed, current, undated


def _costs(conn, sql, earliest, now, boundary):
    days, undated = {}, 0
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for block in table_blocks(conn, sql, ('create_time', 'amount')):
        closed, current, missing = _cost_block(block, earliest, today)
        undated += missing
        for day, amount in closed.items():
            _add_amount(days, day, amount)
        for at, value in current:
            if at <= now:
                _add_amount(days, at.date(), value)
            else:
                boundary[0] = min(boundary[0], at)
    return (None if undated else days), undated


def _sum_days(days, start, stop):
    if days is None:
        return None
    total = Decimal(0)
    for day, amount in days.items():
        if start <= day < stop:
            if amount is None:
                return None
            total += amount
    return total


def _financials(conn, receipts, undated_orders, starts, earliest, now, boundary):
    """同一份逐日账目汇总当期和对照期。截止昨日的两个完整周不含今天。"""
    commissions, undated_commissions = _optional(
        _costs, conn, 'SELECT create_time, amount FROM invitation_earnings', earliest, now, boundary
    ) or (None, None)
    bonuses, undated_rewards = _optional(
        _costs, conn, 'SELECT create_time, amount FROM invitation_milestone_rewards', earliest, now, boundary
    ) or (None, None)

    def interval(start, stop):
        amount = _sum_days(receipts, start, stop)
        commission = _sum_days(commissions, start, stop)
        rewards = _sum_days(bonuses, start, stop)
        after_rewards = None
        if not undated_orders and None not in (amount, commission, rewards):
            after_rewards = amount - commission - rewards
        # 延续有支付时间的订单小计，但不把无时间的旧单误报为零收入。
        if undated_orders and amount == 0:
            amount = None
        return {'amount': _money(amount), 'commission': _money(commission),
                'rewards': _money(rewards), 'after_rewards': _money(after_rewards)}

    today = now.date()
    one_day = timedelta(days=1)
    recent = today - timedelta(days=7)
    previous = today - timedelta(days=14)
    days = (previous + timedelta(days=i) for i in range(14))
    return {
        'undated_orders': undated_orders,
        'undated_commissions': undated_commissions,
        'undated_rewards': undated_rewards,
        **{key: interval(start.date(), today + one_day) for key, start in starts.items()},
        'closed_week': interval(recent, today),
        'previous_week': interval(previous, recent),
        'daily': [{'date': day.isoformat(), **interval(day, day + one_day)} for day in days],
    }


@lru_cache(maxsize=256)
def _order_block(rows, earliest, today):
    """对比原始字段复用历史分块。只保留早期付款人和近期分日小计，不能按日期字符串求最小值。"""
    prior, unknown, closed, current = set(), Counter(), {}, []
    for name, raw_time, amount, level in rows:
        at = beijing_datetime(raw_time)
        if at is None:
            unknown[name] += 1
        elif at < earliest:
            prior.add(name)
        else:
            value = _amount(amount)
            level = level if level in ('basic', 'advanced') else 'other'
            if at >= today:
                current.append((at, name, level, value))
                continue
            day = at.date()
            if day not in closed:
                closed[day] = Counter(), Counter(), {}
            buyers, counts, amounts = closed[day]
            buyers[name] += 1
            counts[level] += 1
            _add_amount(amounts, level, value)
    return prior, unknown, closed, current


def _payments(conn, today, week, now, boundary):
    starts = {'today': today, 'week': week, 'month': today.replace(day=1)}
    earliest = min(starts['month'], today - timedelta(days=14))
    groups = {
        key: {level: {'orders': 0, 'amount': Decimal(0)} for level in ('basic', 'advanced', 'other')}
        for key in starts
    }
    customers = {key: Counter() for key in starts}
    prior, first, undated, receipts = set(), {}, Counter(), {}

    def merge(day, buyers, counts, amounts):
        for name in buyers:
            first[name] = min(first.get(name, day), day)
        for amount in amounts.values():
            _add_amount(receipts, day, amount)
        for key, start in starts.items():
            if day < start.date():
                continue
            customers[key].update(buyers)
            for level, orders in counts.items():
                bucket = groups[key][level]
                bucket['orders'] += orders
                _add_amount(bucket, 'amount', amounts[level])

    sql = "SELECT username, pay_time, amount, member_type FROM orders WHERE status = 'paid'"
    for block in table_blocks(conn, sql, ('username', 'pay_time', 'amount', 'member_type')):
        old, missing, closed, current = _order_block(block, earliest, today)
        prior.update(old)
        undated.update(missing)
        for day, summary in closed.items():
            merge(day, *summary)
        for at, name, level, value in current:
            if at <= now:
                merge(at.date(), {name: 1}, {level: 1}, {level: value})
            else:
                boundary[0] = min(boundary[0], at)

    result = _financials(conn, receipts, sum(undated.values()), starts, earliest, now, boundary)
    for key, start in starts.items():
        buyers = customers[key]
        # 区间内多次付费也只分组一次。无法排除更早有支付记录时，不将其认作首付。
        repeat = sum(name in prior or first[name] < start.date() for name in buyers)
        unknown = sum(name in undated and name not in prior and first[name] >= start.date() for name in buyers)
        levels = groups[key]
        count = sum(level['orders'] for level in levels.values())
        amounts = [level['amount'] for level in levels.values()]
        total = sum(amounts) if None not in amounts else None
        average = ((total / count).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                   if count and total is not None else None)
        for level in levels.values():
            level['amount'] = _money(level['amount'])
        identifiable = all(buyers)
        result[key].update({
            'orders': count, 'average': _money(average),
            'payers': len(buyers) if identifiable else None,
            'first_payers': len(buyers) - repeat - unknown if identifiable else None,
            'repeat_payers': repeat if identifiable else None,
            'unknown_payers': unknown if identifiable else None,
            **levels,
        })
    return result, customers['week']


def _membership_week(conn, start, now, paid):
    """全部会员的权益变化。续费不算激活，先过期再重开分别计一次。"""
    events = []
    # 与用户增长接口相同，预留两天兼容历史时区，最终以北京时间筛选。
    cutoff = (start.date() - timedelta(days=2)).isoformat()
    for row in conn.execute("""
        SELECT id, username, action, before_expire_time, after_expire_time, created_at
        FROM membership_events WHERE created_at >= ? OR created_at = ''
    """, (cutoff,)):
        at = beijing_datetime(row['created_at'])
        if at is None:
            return None
        if start <= at <= now:
            events.append((at, row['id'], row))
    counts = Counter(row['action'] for _, _, row in events)
    result = {
        'grants': counts['grant'], 'revokes': counts['revoke'],
        'expired': None, 'paid_activations': None, 'grant_activations': None,
        'active_revokes': None, 'renewing_payers': None, 'delta': None,
    }
    # 旧版可能只有已付订单或会员行、没有完整事件。数据不齐时保留可查的后台操作次数。
    if paid is None or paid != Counter(row['username'] for _, _, row in events if row['action'] == 'pay'):
        return result
    changes = _optional(_replay_week, conn, sorted(events), start, now)
    if changes is not None:
        result.update(changes)
    return result


def _replay_week(conn, events, start, now):
    """按事件前后到期时间还原有效期，最后用会员表核对创建时间及当前状态。"""
    latest, opened = {}, {}
    renewing = set()
    expired = activated = granted = revoked = 0
    for at, _, row in events:
        name, action = row['username'], row['action']
        before = beijing_datetime(row['before_expire_time'])
        after = beijing_datetime(row['after_expire_time'])
        if (not name or (name in latest and latest[name] != before)
                or (row['before_expire_time'] is not None and before is None)):
            return None
        active = before is not None and before >= at
        if before is not None and start <= before < at:
            expired += 1
        if action == 'revoke':
            if before is None or row['after_expire_time'] is not None:
                return None
            revoked += active
        elif action in ('pay', 'grant') and after and after > at and (not active or after > before):
            if before is None:
                opened[name] = at
            if action == 'pay' and active:
                renewing.add(name)
            activated += action == 'pay' and not active
            granted += action == 'grant' and not active
        else:
            return None
        latest[name] = after

    for row in conn.execute('SELECT username, create_time, expire_time FROM memberships'):
        name = row['username']
        created = beijing_datetime(row['create_time'])
        expiry = beijing_datetime(row['expire_time'])
        if not name or created is None or expiry is None or created > now or expiry < created:
            return None
        if opened.get(name) != (created if created >= start else None):
            return None
        if latest.pop(name, expiry) != expiry:
            return None
        expired += start <= expiry < now
    if any(latest.values()):
        return None
    return dict(expired=expired, paid_activations=activated, grant_activations=granted,
                renewing_payers=len(renewing),
                active_revokes=revoked, delta=activated + granted - revoked - expired)


def _routing(now):
    # get_login_metrics 在无库时提供默认零值，概览需明确区分无记录和无状态库。
    schema = urp_routing_store.get_routing_store_schema_status()
    if not schema['exists'] or not schema['version'] or schema['needs_migration']:
        return None
    metrics = urp_routing_store.get_login_metrics(get_urp_routing(), now=now.timestamp())
    enabled = [row for row in metrics if row['status'] != 'disabled']
    if not enabled:
        return None
    return {
        'quarantined': sum(row['status'] == 'quarantined' for row in enabled),
        'successes': sum(row['success_15m'] for row in enabled),
        'errors': sum(row['timeouts_15m'] + row['failures_15m'] for row in enabled),
    }


def admin_overview(conn, now):
    with stats_snapshot(conn) as snapshot:
        return _overview(conn, now, snapshot)


def _overview(conn, now, snapshot):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=6)
    with localcontext() as context:
        context.prec = 56  # 金额字段最多 32 位，另为累加和均价预留精度。
        # 同一数据库版本也要处理跨日、时钟回拨、现有记录到达记账时点。
        previous = snapshot.get('sales')
        if previous and previous[0] <= now < previous[1]:
            payments, paid = previous[2:]
        else:
            boundary = [today + timedelta(days=1)]
            payments, paid = _optional(_payments, conn, today, week, now, boundary) or (None, None)
            if (payments and payments['undated_commissions'] is not None
                    and payments['undated_rewards'] is not None):
                snapshot['sales'] = now, boundary[0], payments, paid
        withdrawals, amount = _optional(_withdrawals, conn) or (None, None)
    if 'feedback' not in snapshot:
        feedback = _optional(_feedback, conn)
        if feedback is not None:
            snapshot['feedback'] = feedback
    reports, papers, reported_papers = _moderation_tasks(conn)
    return {
        'date': today.date().isoformat(),
        'generated_at': now.isoformat(timespec='seconds'),
        'payments': payments,
        'membership_week': _optional(_membership_week, conn, week, now, paid),
        'tasks': {
            'feedback': snapshot.get('feedback'),
            'withdrawals': withdrawals,
            'withdrawal_amount': amount,
            'reports': reports,
            'papers': papers,
            'reported_papers': reported_papers,
        },
        'routing': _optional(_routing, now),
    }
