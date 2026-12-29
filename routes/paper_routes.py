"""试卷共享与管理员审核。文件仅由校验身份和状态后的下载端点返回。"""

import sqlite3
from urllib.parse import unquote

from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import send_file
from werkzeug.wsgi import FileWrapper

from auth import require_admin, require_binding
from services import paper_pdf, paper_service as papers
from services.paper_service import PaperError
from services.user_service import get_device_id, get_user_by_device

try:
    from pymysql import MySQLError
except ImportError:
    class MySQLError(Exception):
        pass


paper_bp = Blueprint('papers', __name__)


@paper_bp.before_request
def _restrict_body():
    if request.endpoint == 'papers.upload':
        request.max_form_parts = 8
        request.max_form_memory_size = 128 * 1024
        request.max_content_length = paper_pdf.MAX_BYTES + 64 * 1024
    else:
        request.max_content_length = 16 * 1024


@paper_bp.after_request
def _private(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    return response


@paper_bp.errorhandler(PaperError)
def _error(error):
    if error.code == 'AUTH_EXPIRED' and request.endpoint.startswith('papers.admin_'):
        response = jsonify(success=False, message='管理员身份验证失败', data=None)
        response.headers['X-Admin-Auth'] = 'denied'
        return response, 403
    return jsonify(success=False, data=None, message=str(error), code=error.code), error.status


@paper_bp.errorhandler(RequestEntityTooLarge)
def _too_large(error):
    msg = ('请仅提交一份不超过 20 MB 的 PDF。' if request.endpoint == 'papers.upload'
           else '提交的内容过长。')
    return _error(PaperError('TOO_LARGE', msg, 413))


@paper_bp.errorhandler(sqlite3.Error)
@paper_bp.errorhandler(MySQLError)
def _database_error(error):
    current_app.logger.warning('试卷数据库暂不可用 (%s %s)', request.endpoint, type(error).__name__)
    return _error(PaperError('DATABASE_UNAVAILABLE', '试卷服务暂不可用，请稍后刷新核对。', 503))


def _success(data=None, status=200):
    return jsonify(success=True, message='', data=data), status


def _check_account(user):
    # 仅检查旧标签页，账号的唯一来源始终是 require_binding。
    account = request.headers.get('X-Paper-Account')
    if account is not None and unquote(account) != user['username']:
        raise PaperError('AUTH_EXPIRED', '账号已切换，请重新登录。', 401)


def _admin_user():
    # require_admin 已验证密钥或设备登录凭证。后者在事务内还需复核同一次登录。
    if 'X-Admin-Key' in request.headers:
        return None
    user = get_user_by_device(get_device_id())
    if not user or user['username'] != current_app.config.get('ADMIN_USERNAME'):
        raise PaperError('AUTH_EXPIRED', '管理员身份验证失败', 403)
    return user


def _pagination():
    values = {}
    for key, default, maximum in (('page', '1', 1000000), ('page_size', '12', 50)):
        raw = request.args.get(key, default)
        if not (len(raw) <= 7 and raw.isascii() and raw.isdecimal() and 1 <= int(raw) <= maximum):
            raise PaperError('INVALID_INPUT', '分页参数无效。')
        values[key] = int(raw)
    return {**values, 'query': request.args.get('q', '').strip()}


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise PaperError('INVALID_INPUT', '请提交有效的表单内容。')
    return data


def _attachment(file, name, size):
    # 固定使用 Werkzeug 的迭代器，避开 uWSGI sendfile。每次读 64 KiB，响应关闭时自动关文件。
    def wrap(stream, _buffer_size):
        return FileWrapper(stream, 64 * 1024)

    try:
        response = send_file(file, environ={'wsgi.file_wrapper': wrap}, response_class=current_app.response_class,
                             mimetype='application/pdf', as_attachment=True,
                             download_name=name, etag=False, conditional=False)
        response.content_length = size
        response.headers['Content-Security-Policy'] = "sandbox; default-src 'none'"
        return response
    except BaseException:
        papers.discard_download(file)
        raise


@paper_bp.get('/api/papers')
@require_binding(auth_error=True)
def library(user):
    _check_account(user)
    return _success(papers.list_papers(user, **_pagination()))


@paper_bp.get('/api/papers/mine')
@require_binding(auth_error=True)
def mine(user):
    _check_account(user)
    return _success(papers.list_papers(user, mine=True, **_pagination()))


@paper_bp.post('/api/papers')
@require_binding(auth_error=True)
def upload(user):
    _check_account(user)
    files = list(request.files.items(multi=True))
    if len(files) != 1 or files[0][0] != 'file':
        raise PaperError('INVALID_FILE', '请上传一份 PDF 试卷。')
    try:
        return _success(papers.submit(user, request.form, files[0][1]), 201)
    except (OSError, RuntimeError) as error:
        current_app.logger.warning('试卷处理失败 (%s)', type(error).__name__)
        raise PaperError('UPLOAD_UNAVAILABLE', '暂时无法处理试卷，请稍后重试或联系管理员。', 503) from None


@paper_bp.get('/api/papers/<int:paper_id>/download')
@require_binding(auth_error=True)
def download(user, paper_id):
    _check_account(user)
    return _attachment(*papers.download(user, paper_id))


@paper_bp.post('/api/papers/<int:paper_id>/withdraw')
@require_binding(auth_error=True)
def withdraw(user, paper_id):
    _check_account(user)
    papers.withdraw(user, paper_id)
    return _success()


@paper_bp.post('/api/papers/<int:paper_id>/report')
@require_binding(auth_error=True)
def report(user, paper_id):
    _check_account(user)
    papers.report(user, paper_id, _body())
    return _success()


@paper_bp.get('/api/admin/papers')
@require_admin
def admin_list():
    return _success(papers.list_papers(_admin_user(), admin_status=request.args.get('status', 'pending'),
                                       **_pagination()))


@paper_bp.get('/api/admin/papers/<int:paper_id>/download')
@require_admin
def admin_download(paper_id):
    return _attachment(*papers.download(_admin_user(), paper_id, admin=True))


@paper_bp.post('/api/admin/papers/<int:paper_id>/review')
@require_admin
def admin_review(paper_id):
    return _success(papers.review(_admin_user(), paper_id, _body()))
