"""管理首页只读汇总。缺失的统计保留为 None，不用下单时间或估计值补齐。"""
from collections import Counter
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from itertools import chain, groupby
import logging

from services import chat_service, urp_routing_store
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


def _reports(conn):
    return conn.execute("""
        SELECT COUNT(*) AS total FROM chat_reports r JOIN chat_messages m ON m.id = r.message_id
        WHERE m.room_id = ? AND r.status = 'pending'
    """, (chat_service.ROOM,)).fetchone()['total']


def _add_day(days, day, value):
    previous = days.get(day, Decimal(0))
    days[day] = previous + value if previous is not None and value is not None else None


def _costs(conn, sql, earliest, now):
    """只按实际记账日归集，不读领取凭证、提现，也不触发补发。"""
    days, undated = {}, 0
    for row in conn.execute(sql):
        at = beijing_datetime(row['create_time'])
        if at is None:
            undated += 1
        elif earliest <= at <= now:
            # 邀请活动可配置零奖励，支付订单必须为正数。
            value = Decimal(0) if str(row['amount']) in ('0', '0.0', '0.00') else _amount(row['amount'])
            _add_day(days, at.date(), value)
    # 无法把漏记日期的支出归入任何区间，不能将已知部分当作全部支出。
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


def _financials(conn, receipts, undated_orders, starts, earliest, now):
    """同一份逐日账目汇总当期和对照期。截止昨日的两个完整周不含今天。"""
    commissions, undated_commissions = _optional(
        _costs, conn, 'SELECT amount, create_time FROM invitation_earnings', earliest, now
    ) or (None, None)
    bonuses, undated_rewards = _optional(
        _costs, conn, 'SELECT amount, create_time FROM invitation_milestone_rewards', earliest, now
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


def _payments(conn, today, week, now):
    starts = {'today': today, 'week': week, 'month': today.replace(day=1)}
    earliest = min(starts['month'], today - timedelta(days=14))
    groups = {
        key: {level: {'orders': 0, 'amount': Decimal(0)} for level in ('basic', 'advanced', 'other')}
        for key in starts
    }
    customers = {key: Counter() for key in starts}
    first, undated, receipts = {}, Counter(), {}
    # 只读一次已付订单。历史最早支付需按北京时间比较，不能对混有时区的字符串直接取 MIN。
    for row in conn.execute("SELECT username, pay_time, amount, member_type FROM orders WHERE status = 'paid'"):
        name = row['username']
        at = beijing_datetime(row['pay_time'])
        if at is None:
            undated[name] += 1
            continue
        if at > now:
            continue
        first[name] = min(first.get(name, at), at)
        if at < earliest:
            continue
        level = row['member_type'] if row['member_type'] in ('basic', 'advanced') else 'other'
        value = _amount(row['amount'])
        _add_day(receipts, at.date(), value)
        for key, start in starts.items():
            if at >= start:
                customers[key][name] += 1
                bucket = groups[key][level]
                bucket['orders'] += 1
                total = bucket['amount']
                bucket['amount'] = total + value if total is not None and value is not None else None

    result = _financials(conn, receipts, sum(undated.values()), starts, earliest, now)
    for key, start in starts.items():
        buyers = customers[key]
        # 区间内多次付费也只分组一次。无法排除更早有支付记录时，不将其认作首付。
        repeat = sum(first[name] < start for name in buyers)
        unknown = sum(name in undated and first[name] >= start for name in buyers)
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
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=6)
    with localcontext() as context:
        context.prec = 56  # 金额字段最多 32 位，另为累加和均价预留精度。
        payments, paid = _optional(_payments, conn, today, week, now) or (None, None)
        withdrawals, amount = _optional(_withdrawals, conn) or (None, None)
    return {
        'date': today.date().isoformat(),
        'generated_at': now.isoformat(timespec='seconds'),
        'payments': payments,
        'membership_week': _optional(_membership_week, conn, week, now, paid),
        'tasks': {
            'feedback': _optional(_feedback, conn),
            'withdrawals': withdrawals,
            'withdrawal_amount': amount,
            'reports': _optional(_reports, conn),
        },
        'routing': _optional(_routing, now),
    }
