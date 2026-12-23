"""出成绩邮件提醒独立后台调度进程入口。

推荐以独立 systemd 服务或 cron --once 运行，避免占用 Gunicorn 前台请求线程。
示例：
    python -m services.grade_alert_worker --once
    python -m services.grade_alert_worker
"""
import argparse
import json
import logging
import signal
import sys
import time

from database import init_db
from services.grade_alert_scheduler import default_owner_id, load_scheduler_config, run_scheduler_tick


def _configure_logging():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s [grade-alert-worker] %(message)s',
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description='URP 会员出成绩邮件提醒独立低并发调度进程')
    parser.add_argument('--once', action='store_true', help='仅执行一轮调度并退出（适合 cron 或验证）')
    args = parser.parse_args(argv)

    _configure_logging()
    init_db()
    cfg = load_scheduler_config()
    owner_id = default_owner_id()
    stopping = False

    def _handle_signal(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        result = run_scheduler_tick(owner_id=owner_id, scheduler_config=cfg)
        print(json.dumps(result, ensure_ascii=False))
        return 0

    logging.info('启动出成绩邮件提醒调度进程 owner=%s tick=%ss', owner_id, cfg.tick_seconds)
    while not stopping:
        try:
            result = run_scheduler_tick(owner_id=owner_id, scheduler_config=cfg)
            logging.info('调度轮次完成: %s', json.dumps(result, ensure_ascii=False))
        except Exception:
            logging.exception('出成绩提醒调度轮次发生异常，下轮重试')
        # 分段休眠以快速响应 SIGTERM
        deadline = time.monotonic() + cfg.tick_seconds
        while not stopping and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    logging.info('出成绩邮件提醒调度进程已安全退出')
    return 0


if __name__ == '__main__':
    sys.exit(main())
