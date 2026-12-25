import logging
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("devops-bot")



from src.domains.runtime.engine import probe_dispatch as _probe_dispatch
from src.domains.runtime.engine.probe_defaults import resolve_probe_interval_seconds

_PROBE_INTERVAL = resolve_probe_interval_seconds()

_probe_results: dict = {}
_probe_lock = threading.Lock()
_probe_thread = None
_probe_started = False
_last_probe_time: float = 0
_probing: bool = False


def _probe_engine(engine_name: str, cli_path: str) -> dict:
    return _probe_dispatch.probe_deep(engine_name, cli_path)


def _probe_loop():
    global _last_probe_time, _probing
    while True:
        if _probing:
            time.sleep(_PROBE_INTERVAL)
            continue
        from src.domains.runtime.public import local_engine_recognition_disabled
        if local_engine_recognition_disabled():
            _last_probe_time = time.time()
            time.sleep(_PROBE_INTERVAL)
            continue
        with _probe_lock:
            _probing = True
        try:
            from src.domains.runtime.public import discover_backends
            engines = discover_backends()
            for eng in engines:
                if not eng.get("installed"):
                    with _probe_lock:
                        _probe_results[eng["name"]] = {
                            "status": "skip", "latency": 0,
                            "last_probe": datetime.now(timezone.utc).isoformat(),
                            "error": "not installed",
                        }
                    continue
                log.info(f"engine probe: testing {eng['name']}...")
                result = _probe_engine(eng["name"], eng.get("cli_path", ""))
                result["last_probe"] = datetime.now(timezone.utc).isoformat()
                with _probe_lock:
                    _probe_results[eng["name"]] = result
                log.info(f"engine probe: {eng['name']} -> {result['status']} ({result['latency']}s)")
            _last_probe_time = time.time()
        except Exception as e:
            log.warning(f"engine probe loop error: {e}")
        finally:
            with _probe_lock:
                _probing = False
        time.sleep(_PROBE_INTERVAL)


def start_probe():
    global _probe_thread, _probe_started
    if _probe_started:
        return
    _probe_started = True
    _probe_thread = threading.Thread(target=_probe_loop, daemon=True, name="engine-probe")
    _probe_thread.start()
    log.info(f"Engine probe thread started ({_PROBE_INTERVAL}s interval)")


def get_probe_results() -> dict:
    with _probe_lock:
        return dict(_probe_results)


def probe_now(engine_name: str = "") -> dict:
    from src.domains.runtime.public import local_engine_recognition_disabled
    if local_engine_recognition_disabled():
        return {"status": "skip", "latency": 0,
                "error": "local engine recognition disabled"}
    from src.domains.runtime.public import discover_backends
    engines = discover_backends()
    for eng in engines:
        if engine_name and eng["name"] != engine_name:
            continue
        if not eng.get("installed"):
            continue
        result = _probe_engine(eng["name"], eng.get("cli_path", ""))
        result["last_probe"] = datetime.now(timezone.utc).isoformat()
        with _probe_lock:
            _probe_results[eng["name"]] = result
        return result
    return {"status": "skip", "latency": 0, "error": "engine not found"}


def probe_all_now():
    global _last_probe_time, _probing
    from src.domains.runtime.public import local_engine_recognition_disabled
    if local_engine_recognition_disabled():
        return
    if _probing:
        return
    with _probe_lock:
        _probing = True
    try:
        from src.domains.runtime.public import discover_backends
        engines = discover_backends()
        for eng in engines:
            if not eng.get("installed"):
                with _probe_lock:
                    _probe_results[eng["name"]] = {
                        "status": "skip", "latency": 0,
                        "last_probe": datetime.now(timezone.utc).isoformat(),
                        "error": "not installed",
                    }
                continue
            log.info(f"engine probe (manual): testing {eng['name']}...")
            result = _probe_engine(eng["name"], eng.get("cli_path", ""))
            result["last_probe"] = datetime.now(timezone.utc).isoformat()
            with _probe_lock:
                _probe_results[eng["name"]] = result
            log.info(f"engine probe (manual): {eng['name']} -> {result['status']} ({result['latency']}s)")
        _last_probe_time = time.time()
    finally:
        with _probe_lock:
            _probing = False
