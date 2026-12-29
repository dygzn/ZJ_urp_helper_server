"""
会员系统路由
"""
import os
import hmac
import sqlite3
import traceback
import uuid
from datetime import datetime
from flask import Blueprint, request, jsonify
from database import get_db
from auth import require_binding
from services import config_service
from services.member_service import (
    extend_membership, member_now, membership_status, projected_expiry, _parse_datetime,
    _generate_md5,
    _get_server_url,
    _money,
    _money_string,
    _payment_amount,
    ensure_invitation_earnings,
    get_invitation_earning_total,
    get_referral_milestone_status,
    get_referral_progress,
)
from services.invitation_service import build_invitation_url, get_invitation_link, get_or_create_invitation_link
from constants import PAY_API_URL, MERCHANT_NUM, PAY_SECRET_KEY, MEMBER_PRICES, MEMBER_DURATION_DAYS, DATA_DIR

member_bp = Blueprint('member', __name__)


def _lock_withdrawal_state(conn, username):
    """串行化同一用户的提现余额检查；兼容 SQLite 和 MySQL。"""
    if hasattr(conn, 'conn'):
        # MySQL 连接关闭 autocommit 后，FOR UPDATE 会锁定账号主表行，
        # 直到本次提现事务提交或回滚。users 归档后可能没有设备行，
        # 因此不能用设备绑定表作为并发锁。
        conn.execute(
            'SELECT username FROM user_account WHERE username = ? FOR UPDATE',
            (username,),
        ).fetchall()
    else:
        # SQLite 没有 FOR UPDATE；立即取得写锁，避免两个请求同时通过余额检查。
        conn.execute('BEGIN IMMEDIATE')


def _lock_order(conn, order_no):
    """读取并锁定支付订单，保证重复回调只结算一次。"""
    if hasattr(conn, 'conn'):
        return conn.execute(
            'SELECT * FROM orders WHERE order_no = ? FOR UPDATE',
            (order_no,),
        ).fetchone()
    # SQLite 没有 FOR UPDATE；支付回调事务从一开始就取得写锁，
    # 防止两个并发回调同时把同一笔订单当成 pending 结算。
    conn.execute('BEGIN IMMEDIATE')
    return conn.execute(
        'SELECT * FROM orders WHERE order_no = ?',
        (order_no,),
    ).fetchone()


@member_bp.route('/api/member/status', methods=['GET'])
@require_binding
def member_status(user):
    username = user['username']
    with get_db() as conn:
        row = conn.execute(
            'SELECT member_type, expire_time, create_time FROM memberships WHERE username = ?',
            (username,)
        ).fetchone()
    status = membership_status(row)
    status['duration_days'] = MEMBER_DURATION_DAYS
    status['grades_require_member'] = config_service.get_config().get('grades_require_member', True) is not False
    if not status['invalid_expiry']:
        try:
            status['projected_expiry'] = projected_expiry(row, member_now(), MEMBER_DURATION_DAYS).isoformat()
        except ValueError:
            status['projected_expiry'] = None
    return jsonify(success=True, data=status)


_CHECKOUT_SECONDS = 300


def _order_in_progress():
    return jsonify(success=False, code='ORDER_IN_PROGRESS',
                   message='同一方案的订单正在确认，请稍后查看支付记录，暂勿重复下单。'), 409


def _checkout_age(created, now):
    start = _parse_datetime(created)
    return (now - start).total_seconds() if start else _CHECKOUT_SECONDS


def _checkout_candidate(conn, username, member_type, pay_type, requested):
    """续付仅检查原订单。只有用户主动购买时才查找同方案可复用的订单。"""
    if requested:
        lock = ' FOR UPDATE' if hasattr(conn, 'conn') else ''
        return conn.execute(
            """SELECT order_no, pay_url, create_time, status FROM orders
               WHERE order_no=? AND username=? AND member_type=?
                 AND (pay_type=? OR pay_type IS NULL OR pay_type='')""" + lock,
            (requested, username, member_type, pay_type),
        ).fetchone()

    # 兼容升级期间由旧进程结算的订单。旧回调只改状态，不释放新占用标记。
    # 先读后按主键修复，避免空范围 UPDATE 与并发 INSERT 争用 MySQL 间隙锁。
    rows = conn.execute(
        """SELECT order_no, pay_url, create_time, status FROM orders
           WHERE username=? AND member_type=? AND (status='pending' OR checkout_active=1)
             AND (pay_type=? OR pay_type IS NULL OR pay_type='')
           ORDER BY checkout_active DESC, create_time DESC LIMIT 2""",
        (username, member_type, pay_type),
    ).fetchall()
    if rows and rows[0]['status'] != 'pending':
        conn.execute("UPDATE orders SET checkout_active=NULL WHERE order_no=? AND status<>'pending'",
                     (rows[0]['order_no'],))
    return next((row for row in rows if row['status'] == 'pending'), None)


def _request_payment_link(order_no, amount, notify_url, return_url, pay_type):
    """只有网关明确拒绝才能立即释放订单。断线或响应不完整时仍可能收到付款通知。"""
    import requests

    sign = _generate_md5(MERCHANT_NUM + order_no + amount + notify_url + PAY_SECRET_KEY)
    data = {
        'merchantNum': MERCHANT_NUM, 'orderNo': order_no, 'amount': amount,
        'notifyUrl': notify_url, 'returnUrl': return_url, 'payType': pay_type, 'sign': sign,
    }
    try:
        response = requests.post(PAY_API_URL, data=data, timeout=10)
        result = response.json()
    except (requests.RequestException, ValueError):
        return None, None
    if isinstance(result, dict):
        if result.get('success') is False:
            return None, str(result.get('msg') or '支付平台未接受订单，请重试。')
        payload = result.get('data')
        if result.get('success') is True and isinstance(payload, dict):
            url = payload.get('payUrl')
            if isinstance(url, str) and url.strip():
                return url, None
    return None, None


@member_bp.route('/api/member/create_order', methods=['POST'])
@require_binding
def member_create_order(user):
    data = request.get_json() or {}
    if not isinstance(data, dict):
        return jsonify(success=False, message='订单参数无效'), 400
    member_type = data.get('member_type')
    pay_type = data.get('pay_type', 'alipay')
    requested = data.get('order_no')
    if 'order_no' in data and (not isinstance(requested, str) or not requested.strip() or len(requested) > 64):
        return jsonify(success=False, message='请选择有效订单。'), 400
    if not isinstance(member_type, str) or member_type not in MEMBER_PRICES:
        return jsonify(success=False, message='无效的会员类型')
    if pay_type != 'alipay':
        return jsonify(success=False, message='目前仅支持支付宝支付')

    username = user['username']
    amount = MEMBER_PRICES[member_type]
    server_url = _get_server_url()
    notify_url = f"{server_url}/api/member/pay_notify"

    # 预留和过期在同一短事务内完成。唯一索引也覆盖没有持久账号行的临时登录。
    with get_db() as conn:
        if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
            conn.execute('BEGIN IMMEDIATE')
        recent = _checkout_candidate(conn, username, member_type, pay_type, requested)
        now = member_now()
        if requested:
            if recent and recent['status'] == 'paid':
                return jsonify(success=True, data=dict(order_no=recent['order_no'], paid=True))
            if (not recent or recent['status'] != 'pending'
                    or _checkout_age(recent['create_time'], now) >= _CHECKOUT_SECONDS):
                return jsonify(success=False, message='原订单已失效，请刷新页面后核对支付记录。'), 409

        membership = conn.execute(
            'SELECT expire_time FROM memberships WHERE username = ?', (username,)
        ).fetchone()
        try:
            projected_expire = projected_expiry(membership, now, MEMBER_DURATION_DAYS)
        except ValueError as exc:
            return jsonify(success=False, message=str(exc)), 409
        if projected_expire >= datetime(2028, 7, 1) and data.get('operation_warning_confirmed') is not True:
            return jsonify({
                'success': False,
                'requires_confirmation': True,
                'message': '网站2028年六月之后可能不运营，你确定要继续吗？',
                'data': {'expire_time': projected_expire.isoformat()},
            })

        if recent:
            age = _checkout_age(recent['create_time'], now)
            if age < _CHECKOUT_SECONDS:
                if not recent['pay_url'] or age < 0:
                    return _order_in_progress()
                return jsonify(success=True, data=dict(order_no=recent['order_no'],
                                                       pay_url=recent['pay_url'], existing=True))
            expired = conn.execute(
                "UPDATE orders SET status='failed', checkout_active=NULL WHERE order_no=? AND status='pending'",
                (recent['order_no'],),
            )
            if not expired.rowcount:
                return jsonify(success=False, message='订单状态已变化，请查看支付记录。'), 409

        order_no = uuid.uuid4().hex[:20]
        try:
            conn.execute("""INSERT INTO orders
                (order_no, device_id, username, member_type, amount, pay_type, status, create_time,
                 notify_url, checkout_active)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, 1)""",
                (order_no, user['device_id'], username, member_type, amount, pay_type, now.isoformat(), notify_url))
        except Exception as error:
            # 并发的 MySQL 事务可能都没看见对方的预留。只认唯一键冲突，不重放网关请求。
            if (error.args[:1] == (1062,) or
                    isinstance(error, sqlite3.IntegrityError) and 'UNIQUE constraint failed' in str(error)):
                return _order_in_progress()
            raise

    pay_url, rejection = _request_payment_link(
        order_no, amount, notify_url, f"{server_url}/?page=member", pay_type)

    # 通知可能早于网关响应。只给仍由本次创建的待支付订单写链接，绝不覆盖已结算结果。
    with get_db() as conn:
        if pay_url and _checkout_age(now, member_now()) < _CHECKOUT_SECONDS:
            updated = conn.execute(
                """UPDATE orders SET pay_url=? WHERE order_no=? AND status='pending'
                   AND checkout_active=1 AND pay_url IS NULL""", (pay_url, order_no))
            if updated.rowcount:
                return jsonify(success=True, data=dict(order_no=order_no, pay_url=pay_url))
        elif rejection:
            updated = conn.execute(
                "UPDATE orders SET status='failed', checkout_active=NULL WHERE order_no=? AND status='pending'",
                (order_no,))
            if updated.rowcount:
                return jsonify(success=False, message=rejection)
        current = conn.execute('SELECT status FROM orders WHERE order_no=?', (order_no,)).fetchone()
        if current and current['status'] == 'paid':
            return jsonify(success=True, data=dict(order_no=order_no, paid=True))
    return jsonify(success=False, code='ORDER_UNCONFIRMED',
                   message='暂未确认下单结果，请查看支付记录核对。若仍无支付链接，请在 5 分钟后重试。'), 503


@member_bp.route('/api/member/pay_notify', methods=['GET', 'POST'])
def member_pay_notify():
    params = request.args if request.method == 'GET' else request.form

    try:
        order_no = params.get('orderNo', '')
        amount = params.get('amount', '')
        sign_received = params.get('sign', '')

        with get_db() as conn:
            order = conn.execute(
                'SELECT * FROM orders WHERE order_no = ?', (order_no,)
            ).fetchone()

        if not order:
            return 'fail', 400

        state = params.get('state', '')
        sign_expected = _generate_md5(state + MERCHANT_NUM + order_no + amount + PAY_SECRET_KEY)
        if not hmac.compare_digest(sign_received.encode('utf-8'), sign_expected.encode('utf-8')):
            return 'fail', 400

        # 官方协议只有 state=1 表示付款成功；验签不等于确认已支付。
        if state != '1':
            return 'fail', 400
        try:
            paid_amount = _payment_amount(amount)
        except ValueError:
            return 'fail', 400

        with get_db() as conn:
            order = _lock_order(conn, order_no)
            if not order:
                return 'fail', 400
            try:
                expected_amount = _payment_amount(order['amount'])
            except ValueError:
                return 'fail', 400
            if paid_amount != expected_amount:
                return 'fail', 400
            if order['status'] == 'paid':
                ensure_invitation_earnings(conn, order_no=order_no)
                return 'success'

            paid_at = member_now()
            paid_at_iso = paid_at.isoformat()
            conn.execute(
                "UPDATE orders SET status='paid', pay_time=?, checkout_active=NULL WHERE order_no=?",
                (paid_at_iso, order_no)
            )

            extend_membership(conn, order['username'], order['member_type'], MEMBER_DURATION_DAYS, 'pay')

            # Reconcile commission rows idempotently for this paid order.
            ensure_invitation_earnings(conn, order_no=order_no)


        return 'success'

    except Exception:
        with open(os.path.join(DATA_DIR, 'pay_notify_errors.log'), 'a', encoding='utf-8') as f:
            f.write(f'[{member_now().isoformat()}] {traceback.format_exc()}\n')
        return 'fail', 500


@member_bp.route('/api/member/pay_return', methods=['GET', 'POST'])
def member_pay_return():
    return '<script>window.close();window.opener&&window.opener.postMessage("pay_done","*")</script>'


@member_bp.route('/api/invitation/my_inviter', methods=['GET'])
@require_binding
def my_inviter(user):
    username = user['username']
    with get_db() as conn:
        row = conn.execute(
            'SELECT inviter_username FROM invitations WHERE invitee_username = ?',
            (username,)
        ).fetchone()
    if row:
        return jsonify({'success': True, 'data': {'inviter': row['inviter_username']}})
    return jsonify({'success': True, 'data': {'inviter': None}})


@member_bp.route('/api/invitation/link', methods=['GET'])
@require_binding
def invitation_link(user):
    username = user['username']
    with get_db() as conn:
        row = get_invitation_link(conn, username)
    if not row:
        return jsonify({
            'success': True,
            'data': {'has_link': False, 'invite_url': None},
        })
    return jsonify({
        'success': True,
        'data': {
            'has_link': True,
            'invite_url': build_invitation_url(_get_server_url(), row['token']),
            'created': False,
        },
    })


@member_bp.route('/api/invitation/link', methods=['POST'])
@require_binding
def create_invitation_link(user):
    with get_db() as conn:
        invite_url, created = get_or_create_invitation_link(
            conn, user['username'], _get_server_url()
        )
    return jsonify({
        'success': True,
        'data': {
            'has_link': True,
            'invite_url': invite_url,
            'created': created,
        },
    })


@member_bp.route('/api/invitation/earnings', methods=['GET'])
@require_binding
def invitation_earnings(user):
    username = user['username']
    with get_db() as conn:
        ensure_invitation_earnings(conn, inviter_username=username)
        progress = get_referral_progress(conn, username)
        milestones = get_referral_milestone_status(conn, username)
        # 被邀请人充值总额
        total_spending = conn.execute('''
            SELECT SUM(o.amount + 0) as total
            FROM orders o
            INNER JOIN invitations i ON o.username = i.invitee_username
            WHERE i.inviter_username = ? AND o.status = 'paid'
        ''', (username,)).fetchone()
        invitee_total = _money(total_spending['total'] if total_spending else 0)

        # 已产生的收益明细
        rows = conn.execute(
            'SELECT amount, invitee_username, create_time FROM invitation_earnings WHERE username = ? ORDER BY create_time DESC',
            (username,)
        ).fetchall()
        milestone_rows = conn.execute(
            'SELECT milestone_id, amount, create_time FROM invitation_milestone_rewards WHERE username = ? ORDER BY create_time DESC',
            (username,)
        ).fetchall()
        earned = get_invitation_earning_total(conn, username)

        # 已提现
        withdrawn_row = conn.execute(
            "SELECT SUM(amount + 0) as total FROM withdrawals WHERE username = ? AND status != 'rejected'",
            (username,)
        ).fetchone()
        withdrawn = _money(withdrawn_row['total'] if withdrawn_row else 0)

        # 可提现 = 已产生收益 - 已提现
        available = max(earned - withdrawn, _money('0'))

    earnings = [{
        'amount': r['amount'],
        'invitee_username': r['invitee_username'],
        'create_time': r['create_time']
    } for r in rows]
    milestone_earnings = [{
        'milestone_id': r['milestone_id'],
        'amount': r['amount'],
        'create_time': r['create_time'],
    } for r in milestone_rows]
    return jsonify({
        'success': True,
        'data': {
            'invitee_total': _money_string(invitee_total),
            # rate 是旧版字段名，明确标记为阶梯奖励，避免旧客户端继续按百分比误算。
            'rate': '阶梯奖励',
            'commission_mode': 'tiered',
            'reward_per_invitee': progress['current_reward'],
            'effective_invite_count': progress['effective_invite_count'],
            'current_reward': progress['current_reward'],
            'next_level_count': progress['next_level_count'],
            'next_reward': progress['next_reward'],
            'levels': progress['levels'],
            'milestones': milestones,
            'earned': _money_string(earned),
            'withdrawn': _money_string(withdrawn),
            'available': _money_string(available),
            'earnings': earnings,
            'milestone_earnings': milestone_earnings,
        }
    })


@member_bp.route('/api/invitation/withdraw', methods=['POST'])
@require_binding
def invitation_withdraw(user):
    username = user['username']
    data = request.get_json() or {}
    real_name = (data.get('real_name') or '').strip()
    alipay_account = (data.get('alipay_account') or '').strip()

    if not real_name or not alipay_account:
        return jsonify({'success': False, 'message': '请填写姓名和支付宝账号'})

    # 余额检查、待审核检查和写入必须在同一个受保护事务中完成。
    with get_db() as conn:
        _lock_withdrawal_state(conn, username)
        ensure_invitation_earnings(conn, inviter_username=username)
        total_earned = get_invitation_earning_total(conn, username)

        withdrawn_row = conn.execute(
            "SELECT SUM(amount + 0) as total FROM withdrawals WHERE username = ? AND status != 'rejected'",
            (username,)
        ).fetchone()
        total_withdrawn = _money(withdrawn_row['total'] if withdrawn_row else 0)

        available = max(total_earned - total_withdrawn, _money('0'))
        if available <= 0:
            return jsonify({'success': False, 'message': '暂无可提现金额'})

        pending = conn.execute(
            "SELECT id FROM withdrawals WHERE username = ? AND status = 'pending'",
            (username,)
        ).fetchone()
        if pending:
            return jsonify({'success': False, 'message': '你有一笔提现正在审核中，请等待审核完成'})

        conn.execute(
            'INSERT INTO withdrawals (username, real_name, alipay_account, amount, status, create_time) VALUES (?, ?, ?, ?, ?, ?)',
            (username, real_name, alipay_account, format(available.normalize(), 'f'), 'pending', member_now().isoformat())
        )

    return jsonify({'success': True, 'message': f'提现申请已提交，金额 ¥{available:.2f}，请等待管理员审核'})


@member_bp.route('/api/invitation/withdrawals', methods=['GET'])
@require_binding
def invitation_withdrawals(user):
    username = user['username']
    with get_db() as conn:
        rows = conn.execute(
            'SELECT amount, status, create_time, review_time FROM withdrawals WHERE username = ? ORDER BY create_time DESC',
            (username,)
        ).fetchall()
    records = [{
        'amount': r['amount'],
        'status': r['status'],
        'create_time': r['create_time'],
        'review_time': r['review_time']
    } for r in rows]
    return jsonify({'success': True, 'data': records})


@member_bp.route('/api/member/orders', methods=['GET'])
@require_binding
def member_orders(user):
    username = user['username']
    now = member_now()
    with get_db() as conn:
        rows = conn.execute(
            'SELECT order_no, member_type, amount, pay_type, status, create_time, pay_time, pay_url FROM orders WHERE username=? ORDER BY create_time DESC LIMIT 20',
            (username,)
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        if d['status'] == 'pending':
            age = _checkout_age(d['create_time'], now)
            if 0 <= age < _CHECKOUT_SECONDS and d['pay_url']:
                d['active_pay_url'] = d['pay_url']
                d['expire_seconds'] = _CHECKOUT_SECONDS - int(age)
            elif not d['pay_url']:
                d['awaiting_link'] = age < _CHECKOUT_SECONDS
        result.append(d)
    return jsonify({'success': True, 'data': result})
