"""Background and operator-run verification of configured direct URP routes."""
import argparse
import logging
import os
import sqlite3
import threading
import time

from services import urp_routing_store as routing
from services import urp_transport
from services.config_service import get_urp_routing, normalize_urp_url
from urp.login import (
    URP_login, UpstreamUnavailableMessage, _LOGIN_FAILURE_MESSAGES,
    _limit_login_deadline,
)

_logger = logging.getLogger(__name__)
_start_lock = threading.Lock()
_worker = None
_POLL_SECONDS = 10
_ACCOUNT_REJECTED = 'account_rejected'


class ProbeError(Exception):
    pass


def _sign_in(url, username, password):
    with _limit_login_deadline(time.monotonic() + 15):
        helper = URP_login(url, username, password, persist_cookies=False)
        try:
            helper.x.verify = True
            helper.x.trust_env = False
            success, message, _ = helper.login()
            if success is True:
                return True
            if isinstance(message, UpstreamUnavailableMessage):
                return False
            if message in (_LOGIN_FAILURE_MESSAGES['credentials'], _LOGIN_FAILURE_MESSAGES['locked']):
                return _ACCOUNT_REJECTED
            return None
        finally:
            helper.x.close()


def probe_direct(url, *, transport=None):
    url = normalize_urp_url(url)
    settings = get_urp_routing()
    if not any(item['url'] == url for item in settings['direct_urls']):
        raise ProbeError('只能测试后台已配置的直连线路。')
    if transport not in (None, 'zerotier', 'v5vpn', 'auto'):
        raise ProbeError('不支持的线路通道类型。')
    if url.startswith('http://') and os.environ.get('URP_PROBE_ALLOW_HTTP') != '1':
        raise ProbeError('该线路使用明文 HTTP。未明确允许，不会提交测试账号。')
    username = os.environ.get('URP_PROBE_USERNAME')
    password = os.environ.get('URP_PROBE_PASSWORD')
    if not username or not password:
        raise ProbeError('服务器未配置专用测试账号。')
    claim = (
        routing.claim_route_probe(url, transport=transport)
        if transport is not None
        else routing.claim_route_probe(url)
    )
    if claim is None:
        raise ProbeError('上次测试距今不足 60 秒，请稍后再试。')
    return _execute_probe(claim, username, password)


def recover_direct(url, account=None, *, transport=None):
    """复测已启用的隔离线路，支持按当前生效模式或显式 transport 恢复。"""
    settings = get_urp_routing()
    if not any(line['enabled'] and line['url'] == url for line in settings['direct_urls']):
        raise ProbeError('只能恢复当前已启用的直连线路，请刷新线路用量。')
    if transport not in (None, 'zerotier', 'v5vpn', 'auto'):
        raise ProbeError('不支持的线路通道类型。')

    if routing.can_probe_url(url):
        if account is not None:
            raise ProbeError('服务器已配置专用测试账号，请刷新线路用量。')
        username = os.environ['URP_PROBE_USERNAME']
        password = os.environ['URP_PROBE_PASSWORD']
    else:
        # 不能用浏览器提交的 HTTP 确认来放行服务器保存的账号。
        if not isinstance(account, dict):
            raise ProbeError('该线路无法自动探测，请提供专用测试账号。')
        username, password = account.get('username'), account.get('password')
        if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
            raise ProbeError('请输入专用测试账号和密码。')
        if url.startswith('http://') and account.get('allow_http') is not True:
            raise ProbeError('该线路使用明文 HTTP，请先确认学校授权和网络环境。')
        username = username.strip()

    # 仅服务器账号被拒时暂停自动探测。
    manual = username != os.environ.get('URP_PROBE_USERNAME')
    claim = routing.claim_route_probe(url, recovery=True, transport=transport)
    return _execute_probe(claim, username, password, manual=manual)


def _execute_probe(claim, username, password, *, manual=False):
    result = None
    probe_transport = claim[2] if isinstance(claim, (tuple, list)) and len(claim) >= 3 else None
    try:
        if probe_transport in ('zerotier', 'v5vpn'):
            with urp_transport.use_forced_transport(probe_transport):
                result = _sign_in(claim[0], username, password)
        else:
            result = _sign_in(claim[0], username, password)
    finally:
        if result == _ACCOUNT_REJECTED:
            applied = routing.finish_route_probe(claim, success=None, account_rejected=not manual)
        else:
            applied = routing.finish_route_probe(claim, success=result)
    if not applied:
        raise ProbeError('测试期间线路状态已变化，请重新验证。')
    if result == _ACCOUNT_REJECTED:
        if manual:
            raise ProbeError('临时测试账号认证被拒绝，请核对账号和密码后重试。')
        _logger.warning('教务探测账号认证被拒绝，暂停自动探测 15 分钟。')
        raise ProbeError('专用账号认证被拒绝，自动和命令行探测已暂停 15 分钟。核对账号后可在后台立即重试已隔离线路。')
    return result


def run_due_probe():
    username = os.environ.get('URP_PROBE_USERNAME')
    password = os.environ.get('URP_PROBE_PASSWORD')
    if not username or not password:
        return None
    settings = get_urp_routing()
    urls = [item['url'] for item in settings['direct_urls']
            if item['enabled'] and routing.can_probe_url(item['url'])]
    claim = routing.claim_due_probe(urls)
    return _execute_probe(claim, username, password) if claim is not None else None


def _poll():
    while True:
        try:
            run_due_probe()
        except Exception:
            # Do not expose upper-layer exceptions or any credential/session data.
            _logger.warning('本轮教务线路探测未完成。')
        time.sleep(_POLL_SECONDS)


def start_route_probes():
    """Start once per process after fork. SQLite coordinates login attempts across workers."""
    global _worker
    if not routing.probe_credentials_configured():
        return
    with _start_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_poll, name='urp-route-probe', daemon=True)
            try:
                _worker.start()
            except RuntimeError:
                _worker = None
                _logger.warning('无法启动教务线路探测线程。')


def main():
    parser = argparse.ArgumentParser(description='用服务器中的专用账号验证一条教务直连线路。')
    parser.add_argument('url', help='后台已配置的完整直连地址')
    args = parser.parse_args()
    try:
        verified = probe_direct(args.url)
    except ProbeError as exc:
        print(exc)
        return 2
    except (OSError, sqlite3.Error):
        print('无法读取或写入线路状态；请检查运行用户和数据库路径。')
        return 2
    except Exception:
        print('探测未能完成；未确认线路可用。')
        return 2
    if verified is None:
        print('本次登录结果不确定，未更改线路健康状态。')
        return 2
    print('教务登录成功，线路已验证。' if verified else '确认上游不可用，线路已隔离。')
    return 0 if verified else 1


if __name__ == '__main__':
    raise SystemExit(main())
