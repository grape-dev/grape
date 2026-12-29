import sys, os

from src.api.version_check import ensure_python_version
ensure_python_version()

import uvicorn, multiprocessing, signal

_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
if os.path.isfile(_env_path):
    with open(_env_path, "r", encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())


def _start_main():
    uvicorn.run("src.api.main:app", host="0.0.0.0", port=3000, log_level="info", proxy_headers=False)


def _start_webhook():
    uvicorn.run("src.api.run_webhook:app", host="0.0.0.0", port=8080, log_level="info", proxy_headers=False)


_STOP_TIMEOUT = float(os.environ.get("GRAPE_STOP_TIMEOUT", "20"))


def _drain_before_stop() -> float:
    from src.api import drain_state

    if not drain_state.is_main_configured():
        return 0
    drain_state.begin_main_drain()
    _secs = drain_state.drain_seconds()
    if _secs > 0:
        import time
        time.sleep(_secs)
    return _secs


def _shutdown(p1, p2):
    _drain_before_stop()
    p1.terminate()
    p2.terminate()
    for _p in (p1, p2):
        try:
            _p.join(timeout=_STOP_TIMEOUT)
        except Exception:
            pass
    sys.exit(0)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--dev":
        uvicorn.run("src.api.main:app", host="0.0.0.0", port=3000, reload=True, proxy_headers=False)
        sys.exit(0)

    p1 = multiprocessing.Process(target=_start_main, name="main-api")
    p2 = multiprocessing.Process(target=_start_webhook, name="webhook")
    p1.start()
    p2.start()

    signal.signal(signal.SIGINT, lambda *_: _shutdown(p1, p2))
    signal.signal(signal.SIGTERM, lambda *_: _shutdown(p1, p2))
    p1.join()
    p2.join()
