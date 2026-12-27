"""
管理员功能路由
"""
from collections import Counter, defaultdict
from functools import lru_cache
from datetime import date, datetime, timedelta
import sqlite3
import time
from flask import Blueprint, current_app, request, jsonify, render_template
from database import get_db, get_database_config, test_database_config, migrate_sqlite_to_current_database
from auth import require_admin
from services.config_service import (
    get_config, get_urp_routing, is_valid_urp_url, normalize_urp_url,
    update_config, urp_routing_config_version, validate_urp_routing,
)
from services.ad_config_service import get_ad_config, validate_ad_config

from services.member_service import (
    beijing_datetime as _beijing_datetime, extend_membership, lock_membership, member_now,
    membership_status, ensure_invitation_earnings, record_membership_event, _money, _money_string,
)
from services.temporary_session_service import current_temporary_session
from services.ad_service import get_ad_click_stats
from services.activity_service import BEIJING_TIME, get_today_activity
from services.binding_archive_service import preview_archive, execute_archive, historical_users, _table_names
from services.revenue_forecast import revenue_forecast
from services.admin_overview import admin_overview
from services.stats_rollup import batches, stats_snapshot
from services.weekly_activity import weekly_activity
from constants import MEMBER_DURATION_DAYS

admin_bp = Blueprint('admin_bp', __name__)


def _public_config(config):
    """返回管理员前端可见的配置，不把数据库密码发回浏览器。"""
    public = dict(config or {})
    # 不回传已退役的网关密钥或旧线路字段。
    public = {k: v for k, v in public.items() if not k.startswith(('vpn_', 'admin_vpn_'))}
    if 'urp_routing' in public:
        public['urp_routing'] = get_urp_routing(public)
    database = dict(public.get('database') or {})
    mysql = dict(database.get('mysql') or {})
    mysql.pop('password', None)
    database['mysql'] = mysql
    public['database'] = database
    return public


@admin_bp.route('/api/admin/advertisement', methods=['GET', 'PUT'])
@require_admin
def admin_advertisement():
    if request.method == 'GET':
        return jsonify(success=True, data=get_ad_config())
    try:
        ad = validate_ad_config(request.get_json(silent=True))
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 400
    update_config(lambda config: config.update(advertisement=ad))
    return jsonify(success=True, message='广告配置已保存', data=ad)


def _new_commission_stat(username):
    return {
        'username': username,
        'earned': _money('0'),
        'withdrawn': _money('0'),
        'pending_withdraw': _money('0'),
        'invitee_paid_amount': _money('0'),
        'invitees': set(),
        'commission_count': 0,
        'milestone_count': 0,
        'last_earning_time': None,
    }


@admin_bp.route('/admin')
def admin():
    return render_template('admin.html')



@admin_bp.route('/api/admin/invitation_debug', methods=['GET'])
@require_admin
def admin_invitation_debug():
    invitee = (request.args.get('invitee') or '').strip()
    inviter = (request.args.get('inviter') or '').strip()
    if not invitee and not inviter:
        return jsonify({'success': False, 'message': '请提供 invitee 或 inviter 参数'})

    try:
        db_config = get_database_config()
        with get_db() as conn:
            created = ensure_invitation_earnings(
                conn,
                inviter_username=inviter or None,
                invitee_username=invitee or None
            )
            invitation_params = []
            invitation_filters = []
            if invitee:
                invitation_filters.append('invitee_username = ?')
                invitation_params.append(invitee)
            if inviter:
                invitation_filters.append('inviter_username = ?')
                invitation_params.append(inviter)
            invitation_where = ' OR '.join(invitation_filters) or '1=1'
            invitations = conn.execute(
                f'SELECT inviter_username, invitee_username, create_time FROM invitations WHERE {invitation_where} ORDER BY create_time DESC',
                tuple(invitation_params)
            ).fetchall()

            order_params = []
            order_where = '1=0'
            if invitee:
                order_where = 'username = ?'
                order_params.append(invitee)
            orders = conn.execute(
                f'SELECT order_no, username, member_type, amount, status, create_time, pay_time FROM orders WHERE {order_where} ORDER BY create_time DESC LIMIT 20',
                tuple(order_params)
            ).fetchall()

            earning_params = []
            earning_filters = []
            if inviter:
                earning_filters.append('username = ?')
                earning_params.append(inviter)
            if invitee:
                earning_filters.append('invitee_username = ?')
                earning_params.append(invitee)
            earning_where = ' OR '.join(earning_filters) or '1=1'
            earnings = conn.execute(
                f'SELECT username, order_no, invitee_username, amount, rate, create_time FROM invitation_earnings WHERE {earning_where} ORDER BY create_time DESC',
                tuple(earning_params)
            ).fetchall()

            matched_paid_orders = conn.execute('''
                SELECT o.order_no, o.username AS invitee_username, o.amount, o.status,
                       i.inviter_username
                FROM orders o
                LEFT JOIN invitations i ON o.username = i.invitee_username
                WHERE (? = '' OR o.username = ?) AND (? = '' OR i.inviter_username = ?)
                ORDER BY o.create_time DESC
                LIMIT 20
            ''', (invitee, invitee, inviter, inviter)).fetchall()

        return jsonify({
            'success': True,
            'data': {
                'database_type': db_config.get('type'),
                'input': {'invitee': invitee, 'inviter': inviter},
                'created_missing_earnings': created,
                'invitations': [dict(r) for r in invitations],
                'orders': [dict(r) for r in orders],
                'matched_orders_with_inviter': [dict(r) for r in matched_paid_orders],
                'earnings': [dict(r) for r in earnings],
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取邀请调试信息失败: {str(e)}'})


def _registration_day(value):
    if not value:
        return ''
    try:
        registered_at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return ''
    # 历史无时区时间沿用北京时间；带时区的时间先转换再归入自然日。
    if registered_at.tzinfo is not None:
        registered_at = registered_at.astimezone(BEIJING_TIME)
    return registered_at.date().isoformat()


@lru_cache(maxsize=128)
def _registration_block(rows):
    """仅对发生变化的分块重新归集首次绑定日和班级，缓存键不保留完整学号。"""
    daily, classes, members = Counter(), Counter(), Counter()
    for prefix, registered_at, active in rows:
        day = _registration_day(registered_at)
        if day:
            daily[day] += 1
        classes[prefix] += 1
        if active:
            members[prefix] += 1
    return daily, classes, members


def _membership_rates(classes, members):
    groups = {name: defaultdict(lambda: {'users': 0, 'members': 0})
              for name in ('grades', 'majors', 'grade_majors')}
    total = {'users': sum(classes.values()), 'members': sum(members.values())}
    for prefix, number in classes.items():
        valid = len(prefix) == 7 and prefix.isascii() and prefix.isdigit()
        grade = '20' + prefix[:2] if valid else None
        major = prefix[4:7] if valid else None
        for name, key in (('grades', grade), ('majors', major), ('grade_majors', (grade, major))):
            groups[name][key]['users'] += number
            groups[name][key]['members'] += members[prefix]

    def ordered(mapping):
        return sorted(mapping.items(), key=lambda item: str(item[0] or '\uffff'))

    return {
        'total': total,
        'grades': [dict(grade=key, **value) for key, value in ordered(groups['grades'])],
        'majors': [dict(major=key, **value) for key, value in ordered(groups['majors'])],
        'grade_majors': [dict(grade=key[0], major=key[1], **value)
                         for key, value in ordered(groups['grade_majors'])],
    }


def _legacy_paid_orders(conn, members, events, baseline):
    """只为缺失事件且近期付过款的老会员回放完整历史。"""
    eligible = {name for name, row in members.items()
                if name not in events and (created := _beijing_datetime(row['create_time']))
                and created < baseline}
    if not eligible:
        return
    # 预留两天处理 UTC 及其他偏移量，最终边界由 _membership_growth 精确判断。
    cutoff = (baseline.date() - timedelta(days=2)).isoformat()
    recent = conn.execute(
        "SELECT DISTINCT username FROM orders WHERE status='paid' "
        "AND (pay_time >= ? OR ((pay_time IS NULL OR pay_time='') AND create_time >= ?))",
        (cutoff, cutoff),
    )
    names = [row['username'] for row in recent if row['username'] in eligible]
    for start in range(0, len(names), 400):
        batch = names[start:start + 400]
        params = ','.join('?' for _ in batch)
        yield from conn.execute(
            f"SELECT username, pay_time, create_time FROM orders WHERE status='paid' AND username IN ({params})",
            tuple(batch),
        )


def _membership_growth(rows, memberships, now, events=None, paid_orders=None, order_conn=None):
    users = {row['username'] for row in rows}
    now_bj = _beijing_datetime(now) or datetime.now(BEIJING_TIME)
    today = now_bj.date()
    baseline_date = today - timedelta(days=7)
    baseline_at = datetime(today.year, today.month, today.day, tzinfo=BEIJING_TIME) - timedelta(days=6)

    member_map = {}
    current = 0
    for member in memberships:
        username = member['username']
        if username not in users:
            continue
        member_map[username] = member
        expiry = _beijing_datetime(member['expire_time'])
        if expiry is not None and expiry >= now_bj:
            current += 1

    earliest_event = {}
    for idx, event in enumerate(events or ()):
        username = event['username']
        if username not in users:
            continue
        event_at = _beijing_datetime(event['created_at'])
        if event_at is None or event_at < baseline_at:
            continue
        try:
            event_id = int(event['id'])
        except (KeyError, IndexError, TypeError, ValueError):
            event_id = idx
        prev = earliest_event.get(username)
        if prev is None or (event_at, event_id) < (prev[0], prev[1]):
            earliest_event[username] = (event_at, event_id, event)
    first_event_after_baseline = {username: item[2] for username, item in earliest_event.items()}

    if order_conn is not None:
        paid_orders = _legacy_paid_orders(order_conn, member_map, first_event_after_baseline, baseline_at)
    orders_by_user = defaultdict(list)
    for order in paid_orders or ():
        username = order['username']
        if username not in users:
            continue
        paid_at = _beijing_datetime(order['pay_time']) or _beijing_datetime(order['create_time'])
        if paid_at is not None:
            orders_by_user[username].append(paid_at)
    for timestamps in orders_by_user.values():
        timestamps.sort()

    previous = 0
    candidates = (set(member_map) | set(first_event_after_baseline)) & users
    for username in candidates:
        if username in first_event_after_baseline:
            before_exp = _beijing_datetime(first_event_after_baseline[username]['before_expire_time'])
            if before_exp is not None and before_exp >= baseline_at:
                previous += 1
            continue

        member = member_map[username]
        created = _beijing_datetime(member['create_time'])
        expiry = _beijing_datetime(member['expire_time'])
        if created is None or created >= baseline_at:
            continue

        user_orders = orders_by_user.get(username, [])
        recent_orders = [ts for ts in user_orders if ts >= baseline_at]
        if not recent_orders:
            if expiry is not None and expiry >= baseline_at:
                previous += 1
            continue

        prior_orders = [ts for ts in user_orders if ts < baseline_at]
        sim_expire = None
        for ts in prior_orders:
            base = ts if sim_expire is None or ts > sim_expire else sim_expire
            sim_expire = base + timedelta(days=MEMBER_DURATION_DAYS)
        if sim_expire is not None and sim_expire >= baseline_at:
            previous += 1
            continue

        reset_expire = None
        for ts in recent_orders:
            base = ts if reset_expire is None or ts > reset_expire else reset_expire
            reset_expire = base + timedelta(days=MEMBER_DURATION_DAYS)
        if expiry is not None and reset_expire is not None and (expiry - reset_expire) > timedelta(seconds=60):
            previous += 1

    delta = current - previous
    return {
        'current': current,
        'previous': previous,
        'delta': delta,
        'rate': delta * 100 / previous if previous else None,
        'baseline_date': baseline_date.isoformat(),
    }


@admin_bp.route('/api/admin/overview', methods=['GET'])
@require_admin
def admin_overview_snapshot():
    try:
        with get_db() as conn:
            data = admin_overview(conn, datetime.now(BEIJING_TIME))
    except Exception as error:
        current_app.logger.warning('概览统计暂不可用（%s）', type(error).__name__)
        return jsonify(success=False, message='概览统计暂不可用，请稍后刷新'), 503, {'Cache-Control': 'no-store'}
    return jsonify(success=True, data=data), 200, {'Cache-Control': 'no-store'}


@admin_bp.route('/api/admin/revenue_forecast', methods=['GET'])
@require_admin
def admin_revenue_forecast():
    with get_db() as conn:
        data = revenue_forecast(conn, datetime.now(BEIJING_TIME))
    return jsonify(success=True, data=data), 200, {'Cache-Control': 'no-store'}


def _user_totals(conn, generated_at):
    events = []
    existing_tables = _table_names(conn)
    rows = historical_users(conn, existing=existing_tables)
    memberships = conn.execute('SELECT username, expire_time, create_time FROM memberships').fetchall()
    if 'membership_events' in existing_tables:
        cutoff = (generated_at.date() - timedelta(days=8)).isoformat()
        events = conn.execute(
            'SELECT id, username, before_expire_time, created_at FROM membership_events '
            'WHERE created_at >= ? ORDER BY created_at ASC, id ASC',
            (cutoff,),
        ).fetchall()
    growth = _membership_growth(
        rows, memberships, generated_at, events=events,
        order_conn=conn if 'orders' in existing_tables else None,
    )

    active = set()
    until = generated_at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    for member in memberships:
        expiry = _beijing_datetime(member['expire_time'])
        if expiry and expiry >= generated_at:
            active.add(member['username'])
            if expiry < until:
                # 原有会员判定在到期这一微秒依然有效。
                until = expiry + timedelta(microseconds=1)

    def registrations():
        for row in rows:
            username = row['username'] or ''
            prefix = username[:7] if len(username) >= 7 else '其他'
            yield prefix, row['first_bind_time'], username in active

    daily_counts, classes, members = Counter(), Counter(), Counter()
    for block in batches(registrations()):
        dates, counts, paid = _registration_block(block)
        daily_counts.update(dates)
        classes.update(counts)
        members.update(paid)

    daily = []
    cumulative = 0
    for day in sorted(daily_counts):
        count = daily_counts[day]
        cumulative += count
        daily.append({'date': day, 'count': count, 'total': cumulative})

    class_list = [{'class_id': k, 'count': v} for k, v in sorted(classes.items())]

    return until, dict(total=len(rows), classes=class_list, daily=daily,
                       membership_rates=_membership_rates(classes, members),
                       membership_growth=growth)


@admin_bp.route('/api/admin/users', methods=['GET'])
@require_admin
def admin_users():
    try:
        generated_at = datetime.now(BEIJING_TIME)
        with get_db() as conn, stats_snapshot(conn) as snapshot:
            previous = snapshot.get('users')
            if previous and previous[0] <= generated_at < previous[1]:
                totals = previous[2]
            else:
                until, totals = _user_totals(conn, generated_at)
                snapshot['users'] = generated_at, until, totals
        response = jsonify(success=True, **totals, date=generated_at.date().isoformat(),
                           generated_at=generated_at.isoformat(timespec='seconds'))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as e:
        return jsonify({'success': False, 'message': f'用户统计加载失败: {str(e)}'})


@admin_bp.route('/api/admin/bindings/archive', methods=['GET', 'POST'])
@require_admin
def admin_archive_bindings():
    try:
        from services import binding_archive_service
        if getattr(binding_archive_service, 'PROTOCOL_VERSION', None) != 2:
            raise ValueError('归档模块版本不一致。请更新 services/binding_archive_service.py 并重启所有服务进程，暂勿执行清理')
        if request.method == 'GET':
            response = jsonify(success=True, data=preview_archive())
            response.headers['Cache-Control'] = 'no-store'
            return response
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.get('prepared') is not True:
            return jsonify(success=False, message='请先备份数据库并暂停其他实例和用户入口'), 400
        if payload.get('protocol_version') != 2:
            raise ValueError('操作页面版本过旧，请强制刷新页面并重新预览')
        result = execute_archive(payload.get('fingerprint'), payload.get('batch_id'))
        if (not isinstance(result, dict) or result.get('protocol_version') != 2
                or type(result.get('account_count')) is not int):
            raise ValueError('执行返回旧版或不完整结果，未确认精简成功。请核对旧归档表并完整更新、重启服务，暂勿再次清理')
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 409
    except Exception:
        # 数据库异常可能带 INSERT 参数（账号密码），不将其返回或写入日志。
        return jsonify(success=False, message='归档未完成。请重新预览；若结果不确定，可使用原批次重试。'), 500
    # 只有提交成功后才清理当前进程缓存；其他 worker 由部署流程重启。
    from services.urp_service import _login_cache
    _login_cache.clear()
    return jsonify(success=True, data=result, message='用户资料已按学号合并保存，旧设备及会话明细已清理，请重启所有服务进程后开放用户入口')


@admin_bp.route('/api/admin/ad_stats', methods=['GET'])
@require_admin
def admin_ad_stats():
    try:
        return jsonify({'success': True, 'data': get_ad_click_stats()})
    except Exception as e:
        return jsonify({'success': False, 'message': f'广告统计加载失败: {str(e)}'})

@admin_bp.route('/api/admin/config', methods=['GET'])
@require_admin
def admin_get_config():
    config = get_config()
    return jsonify({'success': True, 'config': _public_config(config)})
@admin_bp.route('/api/admin/config/database', methods=['POST'])
@require_admin
def admin_set_database_config():
    data = request.get_json() or {}
    db_type = (data.get('type') or 'sqlite').lower()
    if db_type not in ('sqlite', 'mysql'):
        return jsonify({'success': False, 'message': '数据库类型只支持 SQLite 或 MySQL/MariaDB'})

    config = get_config()
    existing_db = config.get('database') or {}
    existing_mysql = existing_db.get('mysql') or {}

    if db_type == 'sqlite':
        sqlite_path = (data.get('sqlite_path') or 'data/urp_helper.db').strip()
        database_config = {
            'type': 'sqlite',
            'sqlite_path': sqlite_path,
            'mysql': existing_mysql,
        }
    else:
        mysql = data.get('mysql') or {}
        password = mysql.get('password')
        if password in (None, '') and existing_db.get('type') == 'mysql':
            password = existing_mysql.get('password', '')
        try:
            mysql_port = int(mysql.get('port') or 3306)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'MySQL 端口必须是数字'}), 400
        if not 1 <= mysql_port <= 65535:
            return jsonify({'success': False, 'message': 'MySQL 端口范围应为 1-65535'}), 400
        database_config = {
            'type': 'mysql',
            'sqlite_path': existing_db.get('sqlite_path', 'data/urp_helper.db'),
            'mysql': {
                'host': (mysql.get('host') or '').strip(),
                'port': mysql_port,
                'database': (mysql.get('database') or '').strip(),
                'user': (mysql.get('user') or '').strip(),
                'password': password or '',
            }
        }

    ok, message = test_database_config(database_config)
    if not ok:
        return jsonify({'success': False, 'message': f'数据库连接失败: {message}'})

    config = update_config(lambda latest: latest.update(database=database_config))
    return jsonify({'success': True, 'message': message, 'config': _public_config(config)})
@admin_bp.route('/api/admin/config/database/migrate_sqlite', methods=['POST'])
@require_admin
def admin_migrate_sqlite_to_database():
    data = request.get_json() or {}
    sqlite_path = (data.get('sqlite_path') or '').strip() or None
    ok, message, result = migrate_sqlite_to_current_database(sqlite_path)
    return jsonify({'success': ok, 'message': message, 'data': result})

@admin_bp.route('/api/admin/config/grades_member', methods=['POST'])
@require_admin
def admin_set_grades_member_required():
    data = request.get_json() or {}
    require_member = data.get('grades_require_member') if isinstance(data, dict) else None
    if not isinstance(require_member, bool):
        return jsonify(success=False, message='成绩会员开关必须是布尔值'), 400
    update_config(lambda config: config.update(grades_require_member=require_member))
    message = '查成绩已设置为需要会员' if require_member else '查成绩已设置为无需会员'
    return jsonify(success=True, message=message, grades_require_member=require_member)


@admin_bp.route('/api/admin/config/member_page', methods=['POST'])
@require_admin
def admin_set_member_page_enabled():
    data = request.get_json() or {}
    enabled = data.get('member_page_enabled') if isinstance(data, dict) else None
    if not isinstance(enabled, bool):
        return jsonify({'success': False, 'message': '前端充值页面开关必须是布尔值'}), 400

    update_config(lambda config: config.update(member_page_enabled=enabled))
    message = '前端充值页面已开启' if enabled else '前端充值页面已隐藏'
    return jsonify(success=True, message=message, member_page_enabled=enabled)


@admin_bp.route('/api/admin/config/url', methods=['POST'])
@require_admin
def admin_switch_url():
    if 'urp_routing' in get_config():
        return jsonify(success=False, message='请在系统配置中管理教务线路。'), 409
    data = request.get_json() or {}

    if 'urls' in data:
        urls = data['urls']
        if (
            not isinstance(urls, list)
            or len(urls) < 2
            or not all(is_valid_urp_url(url) for url in urls)
        ):
            return jsonify({
                'success': False,
                'message': 'URL列表格式错误，需要至少2个有效HTTP/HTTPS地址',
            })

        normalized = [normalize_urp_url(url) for url in urls]

        def replace_urls(config):
            config['urp_urls'] = normalized
            index = config.get('current_url_index', 0)
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(normalized):
                config['current_url_index'] = 0

        config = update_config(replace_urls)
        return jsonify({
            'success': True,
            'message': 'URL列表已更新',
            'config': _public_config(config),
        })

    if 'url_index' in data:
        url_index = data['url_index']
        if isinstance(url_index, bool) or not isinstance(url_index, int):
            return jsonify({'success': False, 'message': 'URL索引必须是整数'})

        class InvalidUrlSwitch(ValueError):
            pass

        def switch_index(config):
            urls = config.get('urp_urls', [])
            if not (0 <= url_index < len(urls)):
                raise InvalidUrlSwitch('URL索引超出范围')
            if not is_valid_urp_url(urls[url_index]):
                raise InvalidUrlSwitch('目标URL无效')
            config['current_url_index'] = url_index

        try:
            config = update_config(switch_index)
        except InvalidUrlSwitch as exc:
            return jsonify({'success': False, 'message': str(exc)})
        return jsonify({
            'success': True,
            'message': f"已切换到URL: {config['urp_urls'][url_index]}",
            'config': _public_config(config),
        })

    return jsonify({'success': False, 'message': '缺少必要参数'})


class _ConfigVersionConflict(Exception):
    def __init__(self, latest_settings):
        super().__init__('线路配置已被其他会话修改，请刷新后重试。')
        self.latest_settings = latest_settings


def _build_urp_routing_payload(
    settings,
    *,
    v5vpn_runtime=None,
    v5vpn=None,
    vpn_comparison=None,
    vpn_comparison_error=None,
    saved=False,
    generated_at=None,
):
    from services.urp_routing_store import (
        can_probe_url, get_login_metrics, get_route_channel_states, get_routing_store_schema_status,
    )
    from services.urp_transport import inspect_v5vpn_runtime
    from services.urp_vpn_health import build_unified_lines, get_vpn_port_comparison

    generated_at = generated_at or datetime.now(BEIJING_TIME)
    ts = generated_at.timestamp()
    schema_status = get_routing_store_schema_status()
    if v5vpn_runtime is None:
        v5vpn_runtime = inspect_v5vpn_runtime(now=ts)
    if v5vpn is None:
        v5vpn = {
            'online': v5vpn_runtime['online'],
            'ports': v5vpn_runtime['ports'],
            'latency_ms': v5vpn_runtime['latency_ms'],
            'checked_at': v5vpn_runtime['checked_at'],
        }

    metrics_unavailable = False
    channel_states = {}
    try:
        routes = get_login_metrics(settings, now=ts, v5vpn_ports=v5vpn['ports'] if v5vpn['online'] else ())
        channel_states = get_route_channel_states(
            settings, now=ts, v5vpn_ports=v5vpn['ports'] if v5vpn['online'] else (),
        )
    except (OSError, sqlite3.Error):
        if not saved:
            raise
        routes = []
        metrics_unavailable = True

    if vpn_comparison is None and vpn_comparison_error is None:
        try:
            vpn_comparison = get_vpn_port_comparison(settings, now=ts)
        except (OSError, sqlite3.Error):
            vpn_comparison_error = '双线路对照状态暂不可用，请稍后刷新。'

    for route in routes:
        if route['kind'] == 'direct' and route['status'] == 'quarantined':
            route['recovery'] = 'server' if can_probe_url(route['url']) else 'manual'

    lines = build_unified_lines(settings, routes, vpn_comparison, channel_states, v5vpn_runtime)
    body = {
        'success': True,
        'settings': settings,
        'config_version': urp_routing_config_version(settings),
        'routes': routes,
        'lines': lines,
        'v5vpn': v5vpn,
        'vpn_comparison': vpn_comparison,
        'generated_at': generated_at.isoformat(),
    }
    if schema_status.get('needs_migration'):
        body['store_migration_required'] = True
        body['store_schema_version'] = schema_status['version']
    if vpn_comparison_error:
        body['vpn_comparison_error'] = vpn_comparison_error
    if metrics_unavailable:
        body['message'] = '线路配置已保存，统计暂不可用。'
    return body


@admin_bp.route('/api/admin/urp-routing', methods=['GET', 'POST', 'PATCH'])
@require_admin
def admin_urp_routing():
    from services.urp_transport import get_v5vpn_status, inspect_v5vpn_runtime, validate_v5vpn_availability
    from services.urp_vpn_health import (
        find_urls_needing_probe, get_vpn_port_comparison, schedule_background_vpn_probe,
    )

    v5vpn_runtime = inspect_v5vpn_runtime()
    v5vpn = get_v5vpn_status()

    saved = request.method in ('POST', 'PATCH')
    previous_settings = None
    if saved:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(success=False, message='线路配置格式无效，请刷新后台后再保存。'), 400
        expected_version = payload.get('config_version')
        if request.method == 'PATCH':
            if not isinstance(expected_version, str) or not expected_version.strip():
                return jsonify(success=False, message='缺少有效的配置版本标识，请刷新后台后再保存。'), 400
            expected_version = expected_version.strip()
        elif expected_version is not None:
            if not isinstance(expected_version, str) or not expected_version.strip():
                return jsonify(success=False, message='配置版本标识无效。'), 400
            expected_version = expected_version.strip()

        if request.method == 'POST':
            allowed_keys = {'transport', 'direct_urls', 'config_version'}
            required_keys = {'transport', 'direct_urls'}
            if not set(payload).issubset(allowed_keys) or not required_keys.issubset(set(payload)):
                return jsonify(success=False, message='线路配置格式已更新，请刷新后台后再保存。'), 400
        else:
            allowed_keys = {'transport', 'direct_urls', 'config_version'}
            if not set(payload).issubset(allowed_keys) or not ({'transport', 'direct_urls'} & set(payload)):
                return jsonify(success=False, message='请提供需要更新的生效模式或直连地址列表。'), 400

        holder = {}

        def _apply_update(config):
            current = get_urp_routing(config)
            holder['previous'] = current
            if expected_version is not None and expected_version != urp_routing_config_version(current):
                raise _ConfigVersionConflict(current)
            merged = {
                'transport': payload['transport'] if 'transport' in payload else current['transport'],
                'direct_urls': payload['direct_urls'] if 'direct_urls' in payload else current['direct_urls'],
            }
            validated = validate_urp_routing(merged)
            validate_v5vpn_availability(validated, v5vpn)
            config['urp_routing'] = validated
            holder['settings'] = validated

        try:
            update_config(_apply_update)
        except _ConfigVersionConflict as conflict:
            try:
                latest_body = _build_urp_routing_payload(
                    conflict.latest_settings, v5vpn_runtime=v5vpn_runtime, v5vpn=v5vpn, saved=True,
                )
            except (OSError, sqlite3.Error):
                latest_body = {
                    'settings': conflict.latest_settings,
                    'config_version': urp_routing_config_version(conflict.latest_settings),
                }
            latest_body.update({
                'success': False,
                'code': 'config_version_conflict',
                'message': str(conflict),
            })
            return jsonify(**latest_body), 409
        except ValueError as error:
            return jsonify(success=False, message=str(error)), 400

        settings = holder['settings']
        previous_settings = holder['previous']
    else:
        settings = get_urp_routing()

    generated_at = datetime.now(BEIJING_TIME)
    try:
        body = _build_urp_routing_payload(
            settings,
            v5vpn_runtime=v5vpn_runtime,
            v5vpn=v5vpn,
            saved=saved,
            generated_at=generated_at,
        )
    except (OSError, sqlite3.Error):
        return jsonify(success=False, message='教务线路统计暂不可用，请稍后刷新。'), 503

    if saved:
        # 保存配置后若有新增或已过期的启用线路，仅触发非阻塞异步无凭据补测，不阻塞响应。
        try:
            needed = find_urls_needing_probe(
                settings, body.get('vpn_comparison'), previous_settings=previous_settings,
            )
            if needed:
                body['async_probe_scheduled'] = schedule_background_vpn_probe(needed, settings)
            else:
                body['async_probe_scheduled'] = False
        except Exception:
            body['async_probe_scheduled'] = False

    return jsonify(**body)


@admin_bp.route('/api/admin/urp-routing/vpn-health', methods=['GET', 'POST'])
@require_admin
def admin_urp_vpn_health():
    from services.urp_transport import get_v5vpn_status, inspect_v5vpn_runtime
    from services.urp_vpn_health import get_vpn_port_comparison, refresh_vpn_port_comparison

    if request.args:
        return jsonify(success=False, message='仅支持检测后台已配置的服务，不接受自定义检测目标。'), 400
    if request.method == 'POST':
        raw = request.get_data(as_text=True).strip()
        if raw:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict) or bool(payload):
                return jsonify(success=False, message='仅支持检测后台已配置的服务，不接受自定义检测目标。'), 400

    try:
        if request.method == 'POST':
            vpn_comparison = refresh_vpn_port_comparison()
        else:
            vpn_comparison = get_vpn_port_comparison()
    except (OSError, sqlite3.Error):
        return jsonify(success=False, message='双线路检测状态暂不可用，请稍后刷新。'), 503

    generated_at = datetime.now(BEIJING_TIME)
    settings = get_urp_routing(fresh=True)
    v5vpn_runtime = inspect_v5vpn_runtime(now=generated_at.timestamp())
    v5vpn = get_v5vpn_status()

    try:
        unified_body = _build_urp_routing_payload(
            settings,
            v5vpn_runtime=v5vpn_runtime,
            v5vpn=v5vpn,
            vpn_comparison=vpn_comparison,
            saved=True,
            generated_at=generated_at,
        )
    except (OSError, sqlite3.Error):
        unified_body = {
            'success': True,
            'vpn_comparison': vpn_comparison,
            'v5vpn': v5vpn,
            'generated_at': generated_at.isoformat(),
        }

    unified_body['reused_cached'] = bool(vpn_comparison.get('reused_cached', False))
    unified_body['in_progress'] = bool(vpn_comparison.get('in_progress', False))
    unified_body['cooldown_remaining_s'] = int(vpn_comparison.get('cooldown_remaining_s') or 0)

    return (
        jsonify(**unified_body),
        200,
        {'Cache-Control': 'no-store'},
    )


@admin_bp.post('/api/admin/urp-routing/recover')
@require_admin
def admin_recover_urp_route():
    from services.urp_route_probe import ProbeError, recover_direct
    from services.urp_routing_store import RecoveryBlocked

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('url'), str):
        return jsonify(success=False, message='请选择已隔离的直连线路。'), 400
    transport = data.get('transport')
    if transport is not None and transport not in ('zerotier', 'v5vpn', 'auto'):
        return jsonify(success=False, message='不支持的线路通道类型。'), 400
    try:
        verified = recover_direct(data['url'], data.get('account'), transport=transport)
    except ProbeError as error:
        return jsonify(success=False, message=str(error)), 400
    except RecoveryBlocked as error:
        return jsonify(success=False, message=str(error)), 409
    except (OSError, sqlite3.Error):
        return jsonify(success=False, message='线路状态暂不可用，请稍后刷新。'), 503
    except Exception:
        # 上游异常可能包含请求信息，不能回显或记录原始异常。
        return jsonify(success=False, message='未完成教务线路验证，请稍后重试。'), 502
    if verified is None:
        return jsonify(success=False, message='未能确认登录结果，线路仍处于隔离状态。')
    if not verified:
        return jsonify(success=False, message='教务登录服务暂不可用，线路仍处于隔离状态。')
    return jsonify(success=True, message='教务登录成功，线路已恢复。')


@admin_bp.route('/api/admin/semester', methods=['POST'])
@require_admin
def admin_set_semester_start():
    data = request.get_json()
    date_str = data.get('semester_start', '').strip()
    if not date_str:
        return jsonify({'success': False, 'message': '请提供日期'})
    try:
        parsed = datetime.strptime(date_str, '%Y-%m-%d')
        if parsed.weekday() != 0:
            return jsonify({'success': False, 'message': '日期必须是星期一'})
    except ValueError:
        return jsonify({'success': False, 'message': '日期格式错误，应为 YYYY-MM-DD'})
    def set_semester(config):
        if config.get('semester_start') != date_str:
            config['semester_cache_reset_at_ns'] = time.time_ns()
            config['semester_start'] = date_str

    update_config(set_semester)
    return jsonify({'success': True, 'message': f'学期起始日期已设置为: {date_str}'})


def _membership_expiry(rows, now):
    limits = [timedelta(days=d) for d in (7, 30, 90, 180, 365)]
    counts = [0] * (len(limits) + 1)
    months = defaultdict(int)
    expired = invalid = unbound = 0
    for row in rows:
        expiry = _beijing_datetime(row['expire_time'])
        if expiry is None:
            invalid += 1
        elif expiry < now:
            expired += 1
        else:
            if 'unbound' in row.keys() and row['unbound']:
                unbound += 1
            remaining = expiry - now
            index = next((i for i, limit in enumerate(limits) if remaining <= limit), len(limits))
            counts[index] += 1
            months[expiry.strftime('%Y-%m')] += 1

    return {
        'generated_at': now.isoformat(timespec='seconds'),
        'active': sum(counts), 'expired': expired, 'invalid': invalid, 'unbound': unbound,
        'durations': [
            {'max_days': limit.days if limit else None, 'count': count}
            for limit, count in zip(limits + [None], counts)
        ],
        'months': [{'month': month, 'count': months[month]} for month in sorted(months)],
    }


@admin_bp.route('/api/admin/members/expiry', methods=['GET'])
@require_admin
def admin_members_expiry():
    with get_db() as conn:
        tables = _table_names(conn)
        # 先合并去重，避免按会员反复扫描没有学号索引的旧设备表。
        sources = [f'SELECT username FROM {table}'
                   for table in ('users', 'user_account', 'user_account_archive', 'user_accounts')
                   if table in tables]
        if sources:
            history = ' UNION ALL '.join(sources)
            rows = conn.execute(
                'SELECT m.expire_time, (h.username IS NULL) AS unbound FROM memberships m '
                f'LEFT JOIN (SELECT DISTINCT username FROM ({history}) AS history) h ON h.username=m.username'
            )
        else:
            rows = conn.execute('SELECT expire_time, 1 AS unbound FROM memberships')
        stats = _membership_expiry(rows, datetime.now(BEIJING_TIME))
    return jsonify(success=True, data=stats), 200, {'Cache-Control': 'no-store'}


@admin_bp.route('/api/admin/members', methods=['GET'])
@require_admin
def admin_members():
    username = (request.args.get('username') or '').strip()
    if not username:
        return jsonify({'success': True, 'data': None, 'message': '请提供学号后查询会员信息'})

    with get_db() as conn:
        user = conn.execute(
            '''SELECT username, registered_at AS bind_time
               FROM user_account WHERE username = ? LIMIT 1''',
            (username,)
        ).fetchone()
        member = conn.execute(
            'SELECT username, member_type, expire_time, create_time FROM memberships WHERE username = ?',
            (username,)
        ).fetchone()
        paid_orders = conn.execute(
            "SELECT order_no, member_type, amount, status, create_time, pay_time FROM orders WHERE username = ? ORDER BY create_time DESC LIMIT 5",
            (username,)
        ).fetchall()

    data = {
        'username': username,
        'user_exists': bool(user),
        'bind_time': user['bind_time'] if user else None,
        'membership': {**dict(member), 'status': membership_status(member)} if member else None,
        'recent_orders': [dict(r) for r in paid_orders]
    }
    return jsonify({'success': True, 'data': data})


@admin_bp.route('/api/admin/members/grant', methods=['POST'])
@require_admin
def admin_members_grant():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('username'), str) or not data['username'].strip():
        return jsonify(success=False, message='请提供学号'), 400
    username = data['username'].strip()
    member_type = data.get('member_type', 'basic')
    days = data.get('days', MEMBER_DURATION_DAYS)
    if type(days) is not int or not 1 <= days <= 3652059:
        return jsonify(success=False, message='开通天数须为有效范围内的正整数'), 400
    if member_type not in ('basic', 'advanced'):
        return jsonify(success=False, message='无效的会员类型'), 400

    request_id = data.get('request_id')
    if request_id is not None and (not isinstance(request_id, str) or not request_id.isascii()
                                   or not 16 <= len(request_id) <= 64 or not request_id.isalnum()):
        return jsonify(success=False, message='操作编号无效，请重新查询'), 400
    try:
        with get_db() as conn:
            # 操作回执与会员权益在同一事务内写入。旧版调用方没有编号时仍可开通。
            if request_id:
                claim = conn.execute(
                    'INSERT OR IGNORE INTO admin_grants (request_id, username, requested_type, days) VALUES (?, ?, ?, ?)',
                    (request_id, username, member_type, days),
                )
                if claim.rowcount != 1:
                    receipt = conn.execute('SELECT * FROM admin_grants WHERE request_id=?', (request_id,)).fetchone()
                    if not receipt or (receipt['username'], receipt['requested_type'], receipt['days']) != (username, member_type, days):
                        return jsonify(success=False, message='操作编号冲突，请重新查询'), 409
                    return jsonify(success=True, expire_time=receipt['expire_time'], message='此操作已完成，未重复增加天数')
            final_type, expiry = extend_membership(conn, username, member_type, days, 'grant',
                                                  expected_expiry=data.get('expected_expiry', ...))
            if request_id:
                conn.execute('UPDATE admin_grants SET final_type=?, expire_time=? WHERE request_id=?',
                             (final_type, expiry, request_id))
    except ValueError as exc:
        return jsonify(success=False, message=str(exc)), 400
    type_name = '基础会员' if final_type == 'basic' else '支持版'
    return jsonify(success=True, expire_time=expiry,
                   message=f'已为 {username} 增加 {days} 天{type_name}，到期时间 {expiry[:19].replace("T", " ")}')


@admin_bp.route('/api/admin/members/revoke', methods=['POST'])
@require_admin
def admin_members_revoke():
    data = request.get_json(silent=True)
    username = data.get('username') if isinstance(data, dict) else None
    if not isinstance(username, str) or not username.strip():
        return jsonify(success=False, message='请提供学号'), 400
    username = username.strip()
    with get_db() as conn:
        existing = lock_membership(conn, username)
        result = conn.execute('DELETE FROM memberships WHERE username = ?', (username,))
        if result.rowcount and existing:
            record_membership_event(
                conn, username, 'revoke', existing['expire_time'], None, member_now().isoformat()
            )
    if result.rowcount:
        from services.lab_upload_queue import cancel_queued_tasks
        cancel_queued_tasks(
            username,
            error_code='MEMBER_REQUIRED',
            reason='会员已被撤销，排队中的后台提交已取消',
        )
        return jsonify({'success': True, 'message': f'已撤销 {username} 的会员'})
    return jsonify({'success': False, 'message': f'未找到 {username} 的会员记录'})


@admin_bp.route('/api/admin/auth', methods=['GET'])
@require_admin
def admin_auth():
    temporary = current_temporary_session()
    result = {'success': True}
    if temporary:
        result['expires_in'] = max(0, temporary['expires_at'] - time.time())
    response = jsonify(result)
    response.headers['Cache-Control'] = 'no-store'
    return response


@admin_bp.route('/api/admin/activity/today', methods=['GET'])
@require_admin
def today_activity():
    try:
        data = get_today_activity()
    except OSError:
        response = jsonify(success=False, message='今日活跃统计暂不可用，请稍后刷新或检查服务权限')
        response.status_code = 503
    else:
        if request.args.get('history') == '1':
            try:
                history = weekly_activity.admin_snapshot(date.fromisoformat(data['date']).toordinal())
                data = {**data, 'weekly': history['weekly'], 'daily': history['daily']}
            except Exception as error:
                # 周统计独立存储，不影响当日共享计数。
                current_app.logger.warning('历史活跃统计暂不可用（%s）', type(error).__name__)
        response = jsonify(success=True, data=data)
    response.headers['Cache-Control'] = 'no-store'
    return response


@admin_bp.route('/api/admin/commission/reconcile', methods=['POST'])
@require_admin
def admin_reconcile_commission():
    with get_db() as conn:
        count = ensure_invitation_earnings(conn)
    return jsonify(success=True, message=f'核对完成，补记 {count} 笔邀请佣金')


@admin_bp.route('/api/admin/withdrawals', methods=['GET'])
@require_admin
def admin_withdrawals():
    try:
        with get_db() as conn:
            rows = conn.execute('SELECT * FROM withdrawals').fetchall()
            earnings_rows = conn.execute('SELECT username, amount FROM invitation_earnings').fetchall()
            milestone_rows = conn.execute('SELECT username, amount FROM invitation_milestone_rewards').fetchall()
            withdrawal_amount_rows = conn.execute("SELECT username, amount, status FROM withdrawals WHERE status != 'rejected'").fetchall()

        earned_map = defaultdict(lambda: _money('0'))
        withdrawn_map = defaultdict(lambda: _money('0'))
        for r in earnings_rows:
            earned_map[r['username']] += _money(r['amount'])
        for r in milestone_rows:
            earned_map[r['username']] += _money(r['amount'])
        for r in withdrawal_amount_rows:
            withdrawn_map[r['username']] += _money(r['amount'])

        sorted_rows = sorted(
            rows,
            key=lambda r: (0 if r['status'] == 'pending' else 1, str(r['create_time'] or '')),
            reverse=False
        )
        pending = [r for r in sorted_rows if r['status'] == 'pending']
        others = sorted([r for r in sorted_rows if r['status'] != 'pending'], key=lambda r: str(r['create_time'] or ''), reverse=True)

        result = []
        for r in pending + others:
            earned = earned_map.get(r['username'], _money('0'))
            withdrawn = withdrawn_map.get(r['username'], _money('0'))
            result.append({
                'id': r['id'],
                'username': r['username'],
                'real_name': r['real_name'],
                'alipay_account': r['alipay_account'],
                'amount': r['amount'],
                'status': r['status'],
                'create_time': r['create_time'],
                'review_time': r['review_time'],
                'earned': _money_string(earned),
                'withdrawn': _money_string(withdrawn),
                'available_after': _money_string(max(earned - withdrawn, _money('0')))
            })
        return jsonify({'success': True, 'data': result})
    except Exception as e:
        return jsonify({'success': False, 'message': f'提现列表加载失败: {str(e)}'})
@admin_bp.route('/api/admin/withdrawals/<int:withdrawal_id>/approve', methods=['POST'])
@require_admin
def admin_withdrawals_approve(withdrawal_id):
    return _review_withdrawal(withdrawal_id, 'approved')


@admin_bp.route('/api/admin/withdrawals/<int:withdrawal_id>/reject', methods=['POST'])
@require_admin
def admin_withdrawals_reject(withdrawal_id):
    return _review_withdrawal(withdrawal_id, 'rejected')


def _review_withdrawal(withdrawal_id, status):
    with get_db() as conn:
        result = conn.execute(
            "UPDATE withdrawals SET status=?, review_time=? WHERE id=? AND status='pending'",
            (status, member_now().isoformat(), withdrawal_id),
        )
        if result.rowcount != 1:
            return jsonify(success=False, message='申请已处理或不存在，请核对最新状态'), 409
    return jsonify(success=True, message='已审核通过' if status == 'approved' else '已拒绝')


@admin_bp.route('/api/admin/commission_stats', methods=['GET'])
@require_admin
def admin_commission_stats():
    try:
        with get_db() as conn:
            earnings = conn.execute('SELECT username, invitee_username, amount, create_time FROM invitation_earnings').fetchall()
            milestone_earnings = conn.execute('SELECT username, amount, create_time FROM invitation_milestone_rewards').fetchall()
            withdrawals = conn.execute('SELECT username, amount, status FROM withdrawals').fetchall()
            invitations = conn.execute('SELECT inviter_username, invitee_username FROM invitations').fetchall()
            paid_orders = conn.execute("SELECT username, amount FROM orders WHERE status = 'paid'").fetchall()

        stats = {}
        for e in earnings:
            username = e['username']
            item = stats.setdefault(username, _new_commission_stat(username))
            item['earned'] += _money(e['amount'])
            if e['invitee_username']:
                item['invitees'].add(e['invitee_username'])
            item['commission_count'] += 1
            if e['create_time'] and (not item['last_earning_time'] or e['create_time'] > item['last_earning_time']):
                item['last_earning_time'] = e['create_time']

        for e in milestone_earnings:
            username = e['username']
            item = stats.setdefault(username, _new_commission_stat(username))
            item['earned'] += _money(e['amount'])
            item['milestone_count'] = item.get('milestone_count', 0) + 1
            if e['create_time'] and (not item['last_earning_time'] or e['create_time'] > item['last_earning_time']):
                item['last_earning_time'] = e['create_time']

        for inv in invitations:
            stats.setdefault(
                inv['inviter_username'],
                _new_commission_stat(inv['inviter_username']),
            )['invitees'].add(inv['invitee_username'])

        invitee_to_inviter = {inv['invitee_username']: inv['inviter_username'] for inv in invitations}
        for order in paid_orders:
            inviter = invitee_to_inviter.get(order['username'])
            if not inviter:
                continue
            item = stats.setdefault(inviter, _new_commission_stat(inviter))
            item['invitee_paid_amount'] += _money(order['amount'])

        for w in withdrawals:
            username = w['username']
            item = stats.setdefault(username, _new_commission_stat(username))
            amount = _money(w['amount'])
            if w['status'] != 'rejected':
                item['withdrawn'] += amount
            if w['status'] == 'pending':
                item['pending_withdraw'] += amount

        users = []
        total_earned = _money('0')
        total_withdrawn = _money('0')
        total_available = _money('0')
        total_pending = _money('0')
        total_invitee_paid = _money('0')
        for item in stats.values():
            earned = item['earned']
            withdrawn = item['withdrawn']
            pending = item['pending_withdraw']
            invitee_paid = item['invitee_paid_amount']
            available = max(earned - withdrawn, _money('0'))
            users.append({
                'username': item['username'],
                'earned': _money_string(earned),
                'withdrawn': _money_string(withdrawn),
                'available': _money_string(available),
                'pending_withdraw': _money_string(pending),
                'invitee_paid_amount': _money_string(invitee_paid),
                'invitee_count': len(item['invitees']),
                'commission_count': item['commission_count'],
                'milestone_count': item.get('milestone_count', 0),
                'last_earning_time': item['last_earning_time']
            })
            total_earned += earned
            total_withdrawn += withdrawn
            total_available += available
            total_pending += pending
            total_invitee_paid += invitee_paid

        users.sort(key=lambda u: float(u['earned'] or 0), reverse=True)

        return jsonify({
            'success': True,
            'data': {
                'users': users,
                'summary': {
                    'user_count': len(users),
                    'total_earned': _money_string(total_earned),
                    'total_withdrawn': _money_string(total_withdrawn),
                    'total_available': _money_string(total_available),
                    'total_pending': _money_string(total_pending),
                    'total_invitee_paid': _money_string(total_invitee_paid)
                },
                'total_available': _money_string(total_available)
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'佣金统计加载失败: {str(e)}'})
