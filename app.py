"""
URP教务系统助手 - Flask后端入口
"""
import os
from urllib.parse import urlencode
from flask import Flask, render_template, request, jsonify, redirect, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.security import safe_join
from database import init_db, init_database_connections
from services.activity_service import init_activity_tracking
from services.config_service import ConfigUnavailable, configure_app_security, get_config, get_current_urp_url
from services.ad_service import EVENT_COLUMNS, record_ad_event
from services.ad_config_service import get_ad_config
from services.temporary_session_service import start_temporary_session_cleanup
from services.login_rate_limit_service import init_login_rate_limiting
from routes.auth_routes import auth_bp
from routes.data_routes import data_bp
from routes.wakeup_routes import wakeup_bp
from routes.admin_routes import admin_bp
from routes.member_routes import member_bp
from routes.misc_routes import misc_bp
from routes.wechat_routes import wechat_bp
from routes.lab_routes import lab_bp
from routes.chat_routes import chat_bp
from routes.paper_routes import paper_bp
from routes.webpage_routes import webpage_bp
from routes.grade_alert_routes import grade_alert_bp
from services.chat_service import is_enabled as is_chat_enabled
from services.chat_access_log import install_werkzeug_access_log_filter

class UrpApp(Flask):
    def send_static_file(self, filename):
        version = request.args.get('v')
        path = safe_join(self.static_folder, filename) if version else None
        if not path:
            return super().send_static_file(filename)
        try:
            before = os.stat(path)
        except OSError:
            return super().send_static_file(filename)

        response = super().send_static_file(filename)
        if version == str(before.st_mtime_ns) and response.status_code in (200, 206, 304):
            try:
                after = os.stat(path)
            except OSError:
                return response
            if (os.path.samestat(before, after) and before.st_size == after.st_size
                    and before.st_mtime_ns == after.st_mtime_ns and before.st_ctime_ns == after.st_ctime_ns):
                response.cache_control.public = True
                response.cache_control.no_cache = False
                response.cache_control.max_age = 31536000
                response.cache_control.immutable = True
        return response


app = UrpApp(__name__)
configure_app_security(app)
LOCAL_READ_POOL = os.environ.get('URP_WORKER_ROLE') == 'local'
app.config['LOCAL_READ_POOL'] = LOCAL_READ_POOL
# 与 deploy/local-reads.conf 保持一致。绑定检查会启动日更，必须留在主池。
LOCAL_READ_PATHS = frozenset({
    '/api/urgent_event', '/api/schedule', '/api/exams', '/api/classrooms',
    '/api/wechat/urgent_event', '/api/wechat/schedule', '/api/wechat/exams',
})
if os.environ.get('URP_STATIC_RELEASES') == '1' and not LOCAL_READ_POOL:
    from services.static_release import publish_assets
    try:
        app.config['ASSET_RELEASE'] = publish_assets(app.static_folder)
    except OSError:
        app.logger.exception('无法发布静态资源，继续使用原始静态目录')
init_database_connections(app)
init_login_rate_limiting(app)
INDEX_QUERY_ALLOWLIST = ('page', 'invite')


@app.template_global()
def static_versioned(filename):
    """发布模式使用整棵资源树的内容版本，默认使用单个文件的纳秒修改时间。"""
    release = app.config.get('ASSET_RELEASE')
    if release and filename in release[1]:
        return url_for('static', filename=f'releases/{release[0]}/{filename}')
    try:
        version = os.stat(os.path.join(app.static_folder, filename)).st_mtime_ns
    except OSError:
        # 缺失或暂时不可读的资源仍交由静态路由处理，不中断页面渲染。
        return url_for('static', filename=filename)
    return url_for('static', filename=filename, v=version)


def initialize_database():
    """初始化当前配置的业务数据库及教务线路状态库。"""
    try:
        init_db(admin_username=app.config['ADMIN_USERNAME'])
    except Exception as e:
        print(f"数据库初始化失败，请进入管理员后台检查数据库配置: {e}")
    try:
        from services.urp_routing_store import initialize_routing_store
        initialize_routing_store()
    except Exception as e:
        print(f"教务线路状态库初始化失败: {e}")


# 仅主池初始化或迁移数据库，读取池复用同机主池的文件与数据库。
if not LOCAL_READ_POOL:
    initialize_database()

@app.before_request
def snapshot_request_urp_url():
    if LOCAL_READ_POOL and (request.method not in ('GET', 'HEAD', 'OPTIONS')
                            or request.path not in LOCAL_READ_PATHS):
        return jsonify(success=False, message='该服务仅支持本地查询'), 404
    if request.endpoint != 'static':
        get_current_urp_url()


def start_background_workers():
    """在当前服务进程内启动后台守护线程（幂等，含按 PID 防重复保护）。"""
    if LOCAL_READ_POOL:
        return
    start_temporary_session_cleanup()
    from services.urp_route_probe import start_route_probes
    start_route_probes()
    from services.lab_upload_queue import start_lab_upload_worker
    start_lab_upload_worker()
    from services.classroom_service import start_classroom_prebuild
    start_classroom_prebuild()


def _register_uwsgi_postfork():
    """在 uWSGI prefork 模式下为每个 worker 注册 postfork 后台线程启动钩子。"""
    try:
        from uwsgidecorators import postfork
    except ImportError:
        try:
            import uwsgi
        except ImportError:
            return False
        previous_hook = getattr(uwsgi, 'post_fork_hook', None)

        def _chained_post_fork_hook():
            if callable(previous_hook):
                previous_hook()
            start_background_workers()

        uwsgi.post_fork_hook = _chained_post_fork_hook
        return True

    postfork(start_background_workers)
    return True


_register_uwsgi_postfork()


@app.before_request
def ensure_temporary_session_cleanup():
    if not LOCAL_READ_POOL and request.endpoint != 'static':
        start_background_workers()

# 注册今日活跃及近七日去重计数
init_activity_tracking(app)

# 注册所有 Blueprint
app.register_blueprint(auth_bp)
app.register_blueprint(data_bp)
app.register_blueprint(wakeup_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(member_bp)
app.register_blueprint(misc_bp)
app.register_blueprint(wechat_bp)
app.register_blueprint(lab_bp)
app.register_blueprint(chat_bp)
app.register_blueprint(paper_bp)
app.register_blueprint(webpage_bp)
app.register_blueprint(grade_alert_bp)

@app.errorhandler(ConfigUnavailable)
def handle_config_unavailable(error):
    app.logger.error('暂停处理请求，%s', error)
    message = '系统配置暂时不可用，请稍后重试或联系管理员。'
    response = (jsonify(success=False, message=message) if request.path.startswith('/api/')
                else app.response_class(message, mimetype='text/plain'))
    response.cache_control.no_store = True
    return response, 503


@app.errorhandler(Exception)
def handle_api_exception(error):
    if isinstance(error, HTTPException):
        if request.path.startswith('/api/'):
            return jsonify({
                'success': False,
                'message': error.description,
            }), error.code or 500
        return error

    app.logger.exception('处理请求时发生未捕获异常')
    if request.path.startswith('/api/'):
        return jsonify({
            'success': False,
            'message': '服务器内部错误，请稍后重试',
        }), 500
    raise error

@app.route('/favicon.ico')
def favicon():
    return '', 204

@app.route('/ad-detail')
def ad_detail():
    ad = get_ad_config()
    if not ad['enabled']:
        return render_template('ad_detail.html', ad=ad), 404
    response = render_template('ad_detail.html', ad=ad)
    if request.args.get('source') == 'header':
        try:
            record_ad_event('click')
        except Exception:
            # 统计属于附加能力，数据库异常时不能影响广告详情页正常打开。
            app.logger.exception('广告点击统计写入失败')
    return response


@app.route('/api/ad/event', methods=['POST'])
def ad_event():
    if not get_ad_config()['enabled']:
        return '', 204
    data = request.get_json(silent=True) or {}
    event_type = data.get('event')
    if event_type not in EVENT_COLUMNS:
        return jsonify({'success': False, 'message': '无效的广告事件'}), 400
    try:
        if event_type == 'copy':
            record_ad_event(event_type, username=data.get('username'))
        else:
            record_ad_event(event_type)
    except Exception:
        # 前端统计请求不应影响广告本身的展示和操作。
        app.logger.exception('广告漏斗统计写入失败')
    return '', 204

@app.route('/')
def index():
    if any(key not in INDEX_QUERY_ALLOWLIST for key in request.args):
        clean_params = [
            (key, request.args.get(key))
            for key in INDEX_QUERY_ALLOWLIST
            if request.args.get(key)
        ]
        target = url_for('index')
        if clean_params:
            target = f'{target}?{urlencode(clean_params)}'
        response = redirect(target, code=302)
        response.headers['Cache-Control'] = 'no-store'
        return response
    config = get_config()
    try:
        chat_enabled = is_chat_enabled()
    except Exception as error:
        app.logger.warning('聊天室配置不可用 (%s)', type(error).__name__)
        chat_enabled = False
    return render_template(
        'index.html',
        ad=get_ad_config(),
        chat_enabled=chat_enabled,
        grades_require_member=config.get('grades_require_member', True) is not False,
    )


install_werkzeug_access_log_filter()


if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
    host = '127.0.0.1' if debug else os.environ.get('HOST', '0.0.0.0')
    port = int(os.environ.get('PORT', '5050'))
    app.run(debug=debug, host=host, port=port, use_reloader=debug)
