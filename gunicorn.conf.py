import os
import sys

from gunicorn.glogging import Logger

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from services.chat_access_log import UNSUBSCRIBE_PATH, chat_admin_log_path, skip_chat_poll


class UrpAccessLogger(Logger):
    def access(self, resp, req, environ, request_time):
        path = environ.get('PATH_INFO', '')
        method = environ.get('REQUEST_METHOD', '')
        if skip_chat_poll(method, path, resp.status):
            return
        admin_path = chat_admin_log_path(path)
        if admin_path == UNSUBSCRIBE_PATH:
            self.access_log.info('%s %s %s', method, UNSUBSCRIBE_PATH, resp.status)
            return
        if UNSUBSCRIBE_PATH in environ.get('HTTP_REFERER', ''):
            environ = dict(environ, HTTP_REFERER='-')
        if admin_path is not None:
            self.access_log.info('%s %s %s %.3fs', method, admin_path, resp.status, request_time.total_seconds())
            return
        super().access(resp, req, environ, request_time)


logger_class = UrpAccessLogger



def post_worker_init(worker):
    from services.urp_route_probe import start_route_probes
    start_route_probes()
    from services.lab_upload_queue import start_lab_upload_worker
    start_lab_upload_worker()
