"""Event 进程启动入口（:38081）。

启动：python apps/runtime/webhook/main.py [--port 38081] [--workers 1]
等价：uvicorn src.api.grape_event_server:app --host 0.0.0.0 --port 38081 --workers 1
"""
import os, sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.api.version_check import ensure_python_version
ensure_python_version()


def main():
    import argparse
    import uvicorn
    # Issue #4458 A 组：安装 SIGTERM/SIGINT/atexit/未捕获异常退出钩子（boot_id 配对）。
    from src.kernel.service_lifecycle import install_lifecycle
    install_lifecycle("event")
    from src.api.grape_event_server import app
    parser = argparse.ArgumentParser(description="Grape Event Server (:38081)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GRAPE_PORT", "38081")))
    parser.add_argument("--host", default=os.environ.get("GRAPE_HOST", "0.0.0.0"))
    parser.add_argument("--workers", type=int, default=int(os.environ.get("GRAPE_WORKERS", "1")))
    args = parser.parse_args()
    # Issue #4458：宽限期加宽——长阻塞后被直接判死会丢退出记录；默认 15s（可 env 覆盖）。
    try:
        grace = float(os.environ.get("GRAPE_EVENT_SHUTDOWN_GRACE_S", "15") or 15)
    except (TypeError, ValueError):
        grace = 15.0
    uvicorn.run(app, host=args.host, port=args.port, workers=args.workers,
                log_level="info", timeout_graceful_shutdown=max(0.0, grace))


if __name__ == "__main__":
    main()