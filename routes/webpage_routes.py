"""管理员上传、预览和发布单文件网页，已登录用户仅能读取发布版本。"""

import re
import sqlite3

from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from auth import require_admin, require_binding
from services import webpage_service as pages
from services.user_service import get_device_id, get_user_by_device
from services.webpage_service import WebpageError

try:
    from pymysql import MySQLError
except ImportError:
    class MySQLError(Exception):
        pass


webpage_bp = Blueprint('webpages', __name__)


@webpage_bp.before_request
def _restrict_body():
    if request.endpoint in ('webpages.admin_create', 'webpages.admin_edit'):
        request.max_form_parts = 6
        request.max_form_memory_size = 128 * 1024
        request.max_content_length = pages.MAX_BYTES + 64 * 1024
    else:
        request.max_content_length = 4096


@webpage_bp.after_request
def _private(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = "sandbox; default-src 'none'; frame-ancestors 'none'"
    return response


@webpage_bp.errorhandler(WebpageError)
def _error(error):
    if error.status == 401:
        if request.endpoint.startswith('webpages.admin_'):
            response = jsonify(success=False, message='管理员身份验证失败', data=None)
            response.headers['X-Admin-Auth'] = 'denied'
            return response, 403
        return jsonify(success=False, message=str(error), data=None, code='AUTH_EXPIRED'), 401
    return jsonify(success=False, message=str(error), data=None), error.status


@webpage_bp.errorhandler(RequestEntityTooLarge)
def _too_large(error):
    message = ('请仅上传一个不超过 2 MB 的网页文件。' if request.mimetype == 'multipart/form-data'
               else '提交的内容过长。')
    return _error(WebpageError(message, 413))


@webpage_bp.errorhandler(sqlite3.Error)
@webpage_bp.errorhandler(MySQLError)
def _database_error(error):
    current_app.logger.warning('网页数据库暂不可用 (%s %s)', request.endpoint, type(error).__name__)
    return _error(WebpageError('网页服务暂不可用，请稍后刷新核对。', 503))


def _success(data=None, status=200):
    return jsonify(success=True, message='', data=data), status


def _admin_user():
    if 'X-Admin-Key' in request.headers:
        return None
    user = get_user_by_device(get_device_id())
    if not user or user['username'] != current_app.config.get('ADMIN_USERNAME'):
        raise WebpageError('管理员身份验证失败', 401)
    return user


def _revision(value):
    if type(value) is not int or not 1 <= value <= pages.MAX_INTEGER:
        raise WebpageError('网页版本无效，请刷新列表后重试。')
    return value


def _save(page_id=None):
    user = _admin_user()
    allowed = {'title', 'description', 'category'}
    if page_id is not None:
        allowed.add('revision')
    if (request.mimetype != 'multipart/form-data' or set(request.form) - allowed
            or any(len(values) != 1 for _, values in request.form.lists())):
        raise WebpageError('请提交有效的网页表单。')
    files = list(request.files.items(multi=True))
    if len(files) > 1 or (files and files[0][0] != 'file'):
        raise WebpageError('请仅上传一个网页文件。')
    revision = None
    if page_id is not None:
        raw = request.form.get('revision', '')
        revision = _revision(int(raw) if re.fullmatch(r'[1-9][0-9]{0,15}', raw) else None)
    return pages.save_page(user, request.form.get('title', ''), request.form.get('description', ''),
                           request.files.get('file'), category=request.form.get('category'),
                           page_id=page_id, revision=revision)


def _unique_fields(pairs):
    # 禁止重复提交不同的发布状态或版本号，避免 JSON 解码时后一个值覆盖前一个。
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise WebpageError('请勿重复提交同一字段。')
    return fields


def _body(*keys):
    body = None
    if request.is_json:
        try:
            body = current_app.json.loads(request.get_data(), object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            pass
    if not isinstance(body, dict) or set(body) != {'revision', *keys}:
        raise WebpageError('请提交有效的网页操作。')
    _revision(body['revision'])
    return body


@webpage_bp.get('/api/webpages')
@require_binding(auth_error=True)
def listing(user):
    return _success(pages.list_pages(user))


@webpage_bp.get('/api/webpages/<int:page_id>')
@require_binding(auth_error=True)
def detail(user, page_id):
    return _success(pages.get_page(user, page_id))


@webpage_bp.get('/api/admin/webpages')
@require_admin
def admin_list():
    return _success(pages.list_pages(_admin_user(), admin=True))


@webpage_bp.get('/api/admin/webpages/<int:page_id>')
@require_admin
def admin_detail(page_id):
    return _success(pages.get_page(_admin_user(), page_id, admin=True))


@webpage_bp.post('/api/admin/webpages')
@require_admin
def admin_create():
    return _success(_save(), 201)


@webpage_bp.post('/api/admin/webpages/<int:page_id>')
@require_admin
def admin_edit(page_id):
    return _success(_save(page_id))


@webpage_bp.post('/api/admin/webpages/<int:page_id>/visibility')
@require_admin
def admin_visibility(page_id):
    body = _body('published')
    if type(body['published']) is not bool:
        raise WebpageError('请选择发布或下架。')
    return _success(pages.set_visibility(_admin_user(), page_id, body['revision'], body['published']))


@webpage_bp.delete('/api/admin/webpages/<int:page_id>')
@require_admin
def admin_delete(page_id):
    body = _body()
    pages.delete_page(_admin_user(), page_id, body['revision'])
    return _success()
