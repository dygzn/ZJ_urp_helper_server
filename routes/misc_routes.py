"""
公告、反馈、主题路由
"""
import re
from urllib.parse import unquote
from datetime import datetime
from flask import Blueprint, request, jsonify, current_app
from database import get_db
from auth import require_admin, require_binding
from services import feedback_service
from services.user_service import get_device_id, get_user_by_device

misc_bp = Blueprint('misc', __name__)


@misc_bp.get('/api/site-stats')
def public_site_stats():
    from services.site_stats import site_stats
    return jsonify(success=True, data=site_stats()), 200, {'Cache-Control': 'no-store'}


DEFAULT_SERVICE_STATUS = {
    'status_text': '暂未设置状态',
    'accepting_orders': False,
    'updated_at': None,
}


def _get_service_status():
    with get_db() as conn:
        row = conn.execute('''
            SELECT status_text, accepting_orders, updated_at
            FROM admin_service_status
            WHERE id = 1
        ''').fetchone()

    if not row:
        return dict(DEFAULT_SERVICE_STATUS)

    return {
        'status_text': row['status_text'],
        'accepting_orders': bool(row['accepting_orders']),
        'updated_at': row['updated_at'],
    }


@misc_bp.route('/api/service-status', methods=['GET'])
def get_service_status():
    return jsonify({'success': True, 'data': _get_service_status()})


@misc_bp.route('/api/admin/service-status', methods=['GET'])
@require_admin
def admin_get_service_status():
    return jsonify({'success': True, 'data': _get_service_status()})


@misc_bp.route('/api/admin/service-status', methods=['PUT'])
@require_admin
def admin_update_service_status():
    data = request.get_json(silent=True) or {}
    status_text = data.get('status_text')
    accepting_orders = data.get('accepting_orders')

    if not isinstance(status_text, str) or not status_text.strip():
        return jsonify({'success': False, 'message': '状态文字不能为空'}), 400

    status_text = status_text.strip()
    if len(status_text) > 40:
        return jsonify({'success': False, 'message': '状态文字不能超过40个字符'}), 400

    if not isinstance(accepting_orders, bool):
        return jsonify({'success': False, 'message': '接单状态格式错误'}), 400

    updated_at = datetime.now().isoformat(timespec='seconds')
    with get_db() as conn:
        conn.execute('''
            INSERT OR REPLACE INTO admin_service_status
            (id, status_text, accepting_orders, updated_at)
            VALUES (1, ?, ?, ?)
        ''', (status_text, 1 if accepting_orders else 0, updated_at))

    return jsonify({
        'success': True,
        'message': '状态已更新',
        'data': {
            'status_text': status_text,
            'accepting_orders': accepting_orders,
            'updated_at': updated_at,
        },
    })



# ==================== 公告 ====================

@misc_bp.route('/api/admin/announcements', methods=['GET'])
@require_admin
def admin_get_announcements():
    with get_db() as conn:
        rows = conn.execute('''
            SELECT id, title, content, create_time, is_active
            FROM announcements
            ORDER BY create_time DESC
        ''').fetchall()

        announcements = [{
            'id': row['id'],
            'title': row['title'],
            'content': row['content'],
            'create_time': row['create_time'],
            'is_active': bool(row['is_active'])
        } for row in rows]

    return jsonify({'success': True, 'announcements': announcements})


@misc_bp.route('/api/admin/announcements', methods=['POST'])
@require_admin
def admin_create_announcement():
    data = request.get_json()
    title = data.get('title', '').strip()
    content = data.get('content', '').strip()

    if not title or not content:
        return jsonify({'success': False, 'message': '标题和内容不能为空'})

    with get_db() as conn:
        cursor = conn.execute('''
            INSERT INTO announcements (title, content, create_time, is_active)
            VALUES (?, ?, ?, 1)
        ''', (title, content, datetime.now().isoformat()))
        announcement_id = cursor.lastrowid

    return jsonify({'success': True, 'message': '公告发布成功', 'announcement_id': announcement_id})


@misc_bp.route('/api/admin/announcements/<int:announcement_id>', methods=['PUT'])
@require_admin
def admin_update_announcement(announcement_id):
    data = request.get_json()
    title = data.get('title', '').strip()
    content = data.get('content', '').strip()
    is_active = data.get('is_active', True)

    if not title or not content:
        return jsonify({'success': False, 'message': '标题和内容不能为空'})

    with get_db() as conn:
        cursor = conn.execute('''
            UPDATE announcements SET title = ?, content = ?, is_active = ? WHERE id = ?
        ''', (title, content, 1 if is_active else 0, announcement_id))
        if cursor.rowcount == 0:
            return jsonify({'success': False, 'message': '公告不存在'})

    return jsonify({'success': True, 'message': '公告更新成功'})


@misc_bp.route('/api/admin/announcements/<int:announcement_id>', methods=['DELETE'])
@require_admin
def admin_delete_announcement(announcement_id):
    with get_db() as conn:
        cursor = conn.execute('DELETE FROM announcements WHERE id = ?', (announcement_id,))
        if cursor.rowcount == 0:
            return jsonify({'success': False, 'message': '公告不存在'})

    return jsonify({'success': True, 'message': '公告删除成功'})


def announcement_summary():
    # 与正文列表相同的设备已读规则。一次查询保证标题和数量来自同一快照。
    device_id = get_device_id()
    try:
        with get_db() as conn:
            rows = conn.execute("""
                SELECT a.id, a.title, a.create_time, r.announcement_id AS read_id
                FROM announcements a LEFT JOIN user_read_announcements r
                  ON r.announcement_id = a.id AND r.device_id = ?
                WHERE a.is_active = 1 ORDER BY a.create_time DESC
            """, (device_id,)).fetchall()
    except Exception as error:
        # 合并轮询时，公告读取失败不能覆盖聊天结果。
        current_app.logger.warning('公告摘要读取失败 (%s)', type(error).__name__)
        return {'success': False, 'message': '公告暂时不可用，请稍后重试。'}
    unread = [row for row in rows if row['read_id'] is None]
    first = (unread or rows)[0] if rows else None
    summary = {
        'success': True,
        'unread_count': len(unread),
        'preview': {'id': first['id'], 'title': first['title']} if first else None,
    }
    # 常规无时区 ISO 时间的字典序与页面一致。旧库混用时区或日期格式时，由客户端按原规则选择。
    if len(rows) > 1 and (len({str(r['create_time'])[10:11] for r in rows}) > 1 or any(
            not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?', str(r['create_time']))
            for r in rows)):
        summary['items'] = [dict(id=r['id'], title=r['title'], create_time=r['create_time'],
                                 is_read=r['read_id'] is not None) for r in rows]
    return summary


def _feedback_binding_current(conn, user, *, write=False):
    # 请求到达前设备可能已换号。客户端账号只用于拒绝旧页面，不能作为授权依据。
    expected = request.headers.get('X-Feedback-Account')
    if expected is not None and unquote(expected) != user['username']:
        return False
    return feedback_service.binding_current(conn, user, write=write)


def feedback_indicator_summary():
    """仅供显式请求的站内摘要使用。身份来自设备绑定，与公告的访客可见性分开。"""
    try:
        user = get_user_by_device(get_device_id())
        if not user:
            return {'success': False, 'code': 'AUTH_EXPIRED'}
        with get_db() as conn:
            if not _feedback_binding_current(conn, user):
                return {'success': False, 'code': 'AUTH_EXPIRED'}
            return feedback_service.unread_summary(conn, user['username'])
    except Exception as error:
        current_app.logger.warning('反馈提醒读取失败 (%s)', type(error).__name__)
        return {'success': False}


@misc_bp.route('/api/announcements', methods=['GET'])
def get_announcements():
    announcements = request.headers.get('X-Announcement-Summary') == '1'
    feedback = request.headers.get('X-Feedback-Summary') == '1'
    if announcements or feedback:
        payload = {'success': True}
        if announcements:
            payload['announcement_summary'] = announcement_summary()
            payload['success'] = payload['announcement_summary']['success']
        if feedback:
            payload['feedback_summary'] = feedback_indicator_summary()
        return (jsonify(payload), 200 if payload['success'] else 503, {'Cache-Control': 'private, no-store'})

    device_id = get_device_id()

    with get_db() as conn:
        rows = conn.execute('''
            SELECT a.id, a.title, a.content, a.create_time,
                   r.announcement_id AS read_id, r.never_show
            FROM announcements a LEFT JOIN user_read_announcements r
              ON r.announcement_id = a.id AND r.device_id = ?
            WHERE a.is_active = 1 ORDER BY a.create_time DESC
        ''', (device_id,)).fetchall()
        announcements = []
        for row in rows:
            is_read = row['read_id'] is not None
            never_show = row['never_show'] or 0
            announcements.append({
                'id': row['id'],
                'title': row['title'],
                'content': row['content'],
                'create_time': row['create_time'],
                'is_read': is_read,
                'never_show': bool(never_show)
            })

    response = jsonify({'success': True, 'announcements': announcements})
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@misc_bp.route('/api/announcements/<int:announcement_id>/read', methods=['POST'])
def mark_announcement_read(announcement_id):
    device_id = get_device_id()
    if not device_id:
        return jsonify({'success': False, 'message': '缺少有效设备凭据'}), 401
    data = request.get_json() or {}
    never_show = data.get('never_show', False)

    with get_db() as conn:
        announcement = conn.execute('SELECT id FROM announcements WHERE id = ?', (announcement_id,)).fetchone()
        if not announcement:
            return jsonify({'success': False, 'message': '公告不存在'})

        conn.execute('''
            INSERT OR REPLACE INTO user_read_announcements
            (device_id, announcement_id, read_time, never_show)
            VALUES (?, ?, ?, ?)
        ''', (device_id, announcement_id, datetime.now().isoformat(), 1 if never_show else 0))

    return jsonify({'success': True, 'message': '已标记为已读'})


def _feedback_auth_expired():
    return (jsonify(success=False, code='AUTH_EXPIRED', message='账号已切换或登录已失效。'),
            401, {'Cache-Control': 'private, no-store'})


def _feedback_page(reader, *args, verify_user=None, **kwargs):
    try:
        with get_db() as conn:
            if verify_user and not _feedback_binding_current(conn, verify_user):
                return _feedback_auth_expired()
            result = reader(conn, request.args, *args, **kwargs)
    except feedback_service.InvalidPage:
        return jsonify(success=False, message='反馈分页参数无效'), 400
    if result is None:
        return jsonify(success=False, message='反馈不存在'), 404
    return jsonify(success=True, **result), 200, {'Cache-Control': 'no-store'}


# ==================== 反馈 ====================

@misc_bp.route('/api/feedback', methods=['GET', 'POST'])
@require_binding
def handle_feedback(user):
    if request.method == 'POST':
        data = request.get_json()
        content = data.get('content', '').strip()
        visibility = data.get('visibility', 'self')

        if not content:
            return jsonify({'success': False, 'message': '反馈内容不能为空'})
        if visibility not in ('self', 'public'):
            visibility = 'self'

        created = datetime.now().isoformat()
        with get_db() as conn:
            if not _feedback_binding_current(conn, user, write=True):
                return _feedback_auth_expired()
            cursor = conn.execute('''
                INSERT INTO feedbacks (device_id, username, content, visibility, create_time)
                VALUES (?, ?, ?, ?, ?)
            ''', (user['device_id'], user['username'], content, visibility, created))
            if request.args.get('preview') == '1':
                return jsonify(success=True, message='反馈提交成功', feedback={
                    'id': cursor.lastrowid, 'username': user['username'], 'content': content,
                    'visibility': visibility, 'create_time': created, 'is_own': True, 'replies': [],
                })

        return jsonify({'success': True, 'message': '反馈提交成功'})

    if request.args.keys() & {'scope', 'cursor', 'page_size'}:
        summary = request.headers.get('X-Feedback-Summary') == '1'
        return _feedback_page(feedback_service.student_page, user['username'],
                              verify_user=user, include_summary=summary)

    # 反馈归属跟随认证账号，设备换绑不能继承原账号的私密内容。
    username = user['username']

    with get_db() as conn:
        if not _feedback_binding_current(conn, user):
            return _feedback_auth_expired()
        # 旧页面仍可读取完整列表。按与分页、详情一致的精确账号和可见性规则过滤。
        own, params = feedback_service.owner_match(conn, username)
        public = feedback_service.public_match(conn)
        my_rows = conn.execute(f"""
            SELECT {feedback_service.POST_FIELDS} FROM feedbacks
            WHERE {own} ORDER BY create_time DESC, id DESC
        """, params).fetchall()
        public_rows = conn.execute(f"""
            SELECT {feedback_service.POST_FIELDS} FROM feedbacks
            WHERE {public} AND NOT {own} ORDER BY create_time DESC, id DESC
        """, params).fetchall()

        reply_map = {}
        own, params = feedback_service.owner_match(conn, username, qualified=True)
        public = feedback_service.public_match(conn, qualified=True)
        for reply in conn.execute(f"""
            SELECT r.* FROM feedback_replies r JOIN feedbacks f ON f.id = r.feedback_id
            WHERE {own} OR {public} ORDER BY r.create_time, r.id
        """, params):
            reply_map.setdefault(reply['feedback_id'], []).append(reply)

        def build_feedback(row, is_own):
            feedback = {
                'id': row['id'],
                'username': row['username'],
                'content': row['content'],
                'visibility': row['visibility'],
                'create_time': row['create_time'],
                'is_own': is_own,
                'replies': []
            }
            replies = reply_map.get(row['id'], [])
            for r in replies:
                feedback['replies'].append({
                    'id': r['id'],
                    'username': r['username'],
                    'content': r['content'],
                    'create_time': r['create_time']
                })
            return feedback

        my_feedbacks = [build_feedback(row, True) for row in my_rows]
        public_feedbacks = [build_feedback(row, False) for row in public_rows]

    return jsonify({'success': True, 'my_feedbacks': my_feedbacks, 'public_feedbacks': public_feedbacks})


@misc_bp.get('/api/feedback/unread')
@require_binding(auth_error=True)
def get_unread_feedback_reply(user):
    with get_db() as conn:
        if not _feedback_binding_current(conn, user):
            return _feedback_auth_expired()
        data = feedback_service.unread_reply(conn, user['username'])
    return jsonify(success=True, **data), 200, {'Cache-Control': 'private, no-store'}


@misc_bp.post('/api/feedback/<int:feedback_id>/read')
@require_binding(auth_error=True)
def mark_feedback_reply_read(feedback_id, user):
    body = request.get_json(silent=True)
    reply_id = body.get('reply_id') if isinstance(body, dict) else None
    if type(reply_id) is not int or not 1 <= reply_id < 2**63:
        return jsonify(success=False, message='回复编号无效'), 400
    with get_db() as conn:
        if not _feedback_binding_current(conn, user, write=True):
            return _feedback_auth_expired()
        summary = feedback_service.mark_reply_read(conn, user['username'], feedback_id, reply_id)
    if summary is None:
        return jsonify(success=False, message='反馈不存在'), 404
    return jsonify(success=True, feedback_summary=summary), 200, {'Cache-Control': 'private, no-store'}


@misc_bp.get('/api/feedback/<int:feedback_id>/replies')
@require_binding
def feedback_replies(feedback_id, user):
    return _feedback_page(feedback_service.reply_page, feedback_id, verify_user=user, user=user)


@misc_bp.get('/api/admin/feedback/<int:feedback_id>/replies')
@require_admin
def admin_feedback_replies(feedback_id):
    return _feedback_page(feedback_service.reply_page, feedback_id)


@misc_bp.route('/api/feedback/<int:feedback_id>/reply', methods=['POST'])
@require_binding
def user_reply_feedback(feedback_id, user):
    data = request.get_json()
    content = data.get('content', '').strip()

    if not content:
        return jsonify({'success': False, 'message': '回复内容不能为空'})

    with get_db() as conn:
        if not _feedback_binding_current(conn, user, write=True):
            return _feedback_auth_expired()
        error = feedback_service.save_reply(conn, feedback_id, content, user=user)
        if error:
            return jsonify(success=False, message=error)

        if request.args.get('preview') == '1':
            details = feedback_service.reply_page(conn, {'page_size': str(feedback_service.PREVIEW)},
                                                   feedback_id, user=user)
            return jsonify(success=True, message='回复成功', **details)

    return jsonify({'success': True, 'message': '回复成功'})


@misc_bp.route('/api/admin/feedback', methods=['GET'])
@require_admin
def admin_get_feedback():
    if request.args.keys() & {'filter', 'cursor', 'page_size'}:
        return _feedback_page(feedback_service.admin_page)
    from services.admin_overview import feedback_needs_reply
    with get_db() as conn:
        rows = conn.execute('''
            SELECT id, device_id, username, content, visibility, create_time
            FROM feedbacks ORDER BY create_time DESC
        ''').fetchall()

        reply_map = {}
        for reply in conn.execute('SELECT * FROM feedback_replies ORDER BY create_time ASC, id ASC').fetchall():
            reply_map.setdefault(reply['feedback_id'], []).append(reply)

        feedbacks = []
        for row in rows:
            feedback = {
                'id': row['id'],
                'username': row['username'],
                'content': row['content'],
                'visibility': row['visibility'],
                'create_time': row['create_time'],
                'replies': []
            }
            replies = reply_map.get(row['id'], [])
            feedback['needs_reply'] = feedback_needs_reply(row, replies)
            for r in replies:
                feedback['replies'].append({
                    'id': r['id'],
                    'username': r['username'],
                    'content': r['content'],
                    'create_time': r['create_time']
                })
            feedbacks.append(feedback)

    return jsonify({'success': True, 'feedbacks': feedbacks})


@misc_bp.route('/api/admin/feedback/<int:feedback_id>/reply', methods=['POST'])
@require_admin
def admin_reply_feedback(feedback_id):
    data = request.get_json()
    content = data.get('content', '').strip()

    if not content:
        return jsonify({'success': False, 'message': '回复内容不能为空'})

    with get_db() as conn:
        error = feedback_service.save_reply(conn, feedback_id, content, user=None)
        if error:
            return jsonify(success=False, message=error)

    return jsonify({'success': True, 'message': '回复成功'})


@misc_bp.route('/api/admin/feedback/<int:feedback_id>', methods=['DELETE'])
@require_admin
def admin_delete_feedback(feedback_id):
    with get_db() as conn:
        cursor = conn.execute('DELETE FROM feedbacks WHERE id = ?', (feedback_id,))
        if cursor.rowcount == 0:
            return jsonify({'success': False, 'message': '反馈不存在'})
        conn.execute('DELETE FROM feedback_unread_replies WHERE feedback_id = ?', (feedback_id,))
        conn.execute('DELETE FROM feedback_replies WHERE feedback_id = ?', (feedback_id,))

    return jsonify({'success': True, 'message': '反馈删除成功'})
