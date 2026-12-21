"""2026 秋季会员流水中性情景。按学号去重，金额只用成功支付订单。"""
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import re

from services.activity_service import BEIJING_TIME
from services.binding_archive_service import historical_users
from services.member_service import beijing_datetime, _money


SPRING_START = datetime(2026, 3, 2, tzinfo=BEIJING_TIME)
COHORT_CUTOFF = datetime(2026, 7, 20, tzinfo=BEIJING_TIME)
GROWTH_START = datetime(2026, 12, 21, 16, 14, tzinfo=BEIJING_TIME)
VACATION = datetime(2027, 1, 16, tzinfo=BEIJING_TIME)
END = datetime(2027, 2, 1, tzinfo=BEIJING_TIME)  # 不含当天
BEFORE_BREAK = 350
DURING_BREAK = 300
GROWTH_PLAN = BEFORE_BREAK + DURING_BREAK
PRICE_DAYS = 7
RATES = {'renewal': 55, 'old_free': 9, 'new': 28}
STUDENT = re.compile(r'^(?:23|24|25|26)[0-9]{5}')


def _group(base, rate, paid=0, eligible=None):
    target = (base * rate + 50) // 100
    available = base if eligible is None else eligible
    return dict(base=base, rate=rate, paid=paid, eligible=available,
                remaining=min(available, max(0, target - paid)))


def revenue_forecast(conn, now):
    result = dict(as_of=now.isoformat(), end_date=END.date().isoformat(),
                  remaining=0, groups={}, people=0, price=None)
    if now >= END:
        return dict(result, status='ended')
    if now < GROWTH_START:
        return dict(result, status='upcoming')

    registrations = {}
    for row in historical_users(conn):
        name = row['username']
        registered = beijing_datetime(row['first_bind_time'])
        if STUDENT.match(name or '') and registered and registered <= now:
            registrations[name] = registered

    renewals, paid, earlier = set(), set(), set()
    recent_start = now.date() - timedelta(days=PRICE_DAYS - 1)
    amount, count = Decimal(0), 0
    orders = conn.execute(
        "SELECT username, pay_time, create_time, amount FROM orders WHERE status = 'paid'"
    ).fetchall()
    for row in orders:
        name = row['username']
        at = beijing_datetime(row['pay_time']) or beijing_datetime(row['create_time'])
        if not STUDENT.match(name or '') or not at or at > now:
            continue
        if at < SPRING_START:
            earlier.add(name)
        elif at < COHORT_CUTOFF:
            renewals.add(name)
        else:
            paid.add(name)
        if at.date() >= recent_start:
            value = _money(row['amount'])
            if value.is_finite() and value > 0:
                amount += value
                count += 1

    if not registrations and not renewals:
        return dict(result, status='empty')

    # 复购优先于注册时间，避免换绑等原因将老会员重复归入新客。
    first_time = registrations.keys() - renewals - earlier
    old_free = {u for u in first_time if registrations[u] < COHORT_CUTOFF}
    new = first_time - old_free
    covered = {row['username'] for row in conn.execute(
        'SELECT username, expire_time FROM memberships'
    ).fetchall() if (expiry := beijing_datetime(row['expire_time'])) and expiry >= END}
    groups = {}
    for key, users in [('renewal', renewals), ('old_free', old_free), ('new', new)]:
        groups[key] = _group(len(users), RATES[key], len(users & paid), len(users - paid - covered))

    # 新增用户转入已注册组。若增长落后，也不将全部缺口推给最后几天。
    added = sum(registrations[u] >= GROWTH_START for u in new)
    if now < VACATION:
        time_cap = DURING_BREAK + round(BEFORE_BREAK * ((VACATION - now) / (VACATION - GROWTH_START)))
    else:
        time_cap = round(DURING_BREAK * ((END - now) / (END - VACATION)))
    future = max(0, min(GROWTH_PLAN - added, time_cap))
    groups['future'] = _group(future, RATES['new'])
    people = sum(group['remaining'] for group in groups.values())
    price = (amount / count).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if count else Decimal('3.03')
    return dict(result, status='active', groups=groups, people=people, price=float(price),
                price_orders=count, price_days=PRICE_DAYS, remaining=float(price * people), growth_plan=GROWTH_PLAN,
                growth_added=added, growth_start=GROWTH_START.strftime('%Y-%m-%d %H:%M'),
                vacation=VACATION.date().isoformat(), before_break=BEFORE_BREAK, during_break=DURING_BREAK,
                assumption='假设 1 月中旬起查成绩需要会员。')
