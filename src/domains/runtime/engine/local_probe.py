import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as _CFTimeout

from src.kernel.config import log

LOCAL_PROBE_TIMEOUT = 5

LOCAL_PROBE_MAX_TOTAL = None
MODEL_CALL_TIMEOUT = 5


def _local_probe_acp_timeout() -> float:
    from src.domains.runtime.engine.acp_bootstrap import ACP_CHECK_TIMEOUT
    return ACP_CHECK_TIMEOUT


def _local_probe_total_budget() -> float:
    if LOCAL_PROBE_MAX_TOTAL is not None:
        return LOCAL_PROBE_MAX_TOTAL
    return round(_local_probe_acp_timeout() * 2 + MODEL_CALL_TIMEOUT + 5, 1)

PROBE_HARD_CLASSES = frozenset({"not_installed", "version", "spawn", "model_not_found"})


def probe_fail_is_hard(fail_class: str) -> bool:
    return (fail_class or "").strip().lower() in PROBE_HARD_CLASSES


def _hermes_model_call_probe(timeout: float = MODEL_CALL_TIMEOUT) -> tuple[bool, dict]:
    from src.domains.runtime.engine import engine_model
    try:
        cfg = engine_model.read_hermes_model_config()
        if not cfg:
            return True, {}
        return engine_model.minimal_model_call(cfg, timeout=timeout)
    except Exception as e:
        return True, {"model_call": "skipped: probe error (%s)" % e}


def _opencode_model_call_probe(timeout: float = MODEL_CALL_TIMEOUT) -> tuple[bool, dict, str]:
    from src.domains.runtime.engine import engine_model
    try:
        return engine_model.probe_engine_model_call("opencode", timeout=timeout)
    except Exception as e:
        return True, {"model_call": "skipped: probe error (%s)" % e}, ""


def _probe_fail(eng: dict, fail_class: str, *, version: str = "", latency_ms: int = 0,
                detail: dict | None = None, error: str = "") -> dict:
    hard = probe_fail_is_hard(fail_class)
    out = {**eng, "version": version, "healthy": False,
           "probe_status": "failed" if hard else "degraded",
           "probe_latency": int(latency_ms or 0),
           "probe_fail_class": fail_class, "hard": hard}
    if detail:
        out["probe_detail"] = detail
    if error:
        out["probe_error"] = error
    out.pop("probe_args", None)
    return out


def _probe_one(eng: dict) -> dict:
    cli = eng.get("cli_path") or ""
    if not cli or not eng.get("installed"):
        return _probe_fail(eng, "not_installed")
    _t0 = time.monotonic()
    _probe_detail = {}
    _probe_error = ""
    args = eng.get("probe_args")
    if not args:
        from src.domains.runtime.engine.descriptor import get_registry
        args = get_registry().light_probe_args(eng.get("name"))
    _is_acp_probe = bool(args) and str(args[0]).lower() == "acp"
    _probe_timeout = _local_probe_acp_timeout() if _is_acp_probe else LOCAL_PROBE_TIMEOUT
    try:
        res = subprocess.run([cli] + args, capture_output=True, text=True, timeout=_probe_timeout)
    except subprocess.TimeoutExpired:
        return _probe_fail(eng, "spawn", latency_ms=int((time.monotonic() - _t0) * 1000),
                           error=f"probe timeout ({_probe_timeout}s)")
    except Exception as e:
        return _probe_fail(eng, "spawn", latency_ms=int((time.monotonic() - _t0) * 1000),
                           error=f"probe spawn failed: {e}")
    latency_ms = int((time.monotonic() - _t0) * 1000)
    healthy = res.returncode == 0
    version = (res.stdout or "").strip().split("\n")[0][:60] if healthy else ""
    if not healthy:
        return _probe_fail(eng, "version", latency_ms=latency_ms,
                           error=(res.stderr or "").strip()[:200])
    if eng.get("acp_probe"):
        from src.domains.runtime.engine.acp_bootstrap import _acp_check
        _budget = round(max(1.0, _probe_timeout - (time.monotonic() - _t0)), 2)
        try:
            healthy = _acp_check(cli, timeout=_budget)
        except Exception as e:
            healthy = False
            _probe_error = f"acp handshake error: {e}"
        if not healthy:
            return _probe_fail(eng, "acp", version=version, latency_ms=latency_ms,
                               error=_probe_error)
        healthy, _probe_detail = _hermes_model_call_probe()
        if not healthy:
            return _probe_fail(eng, "model_not_found", version=version,
                               latency_ms=latency_ms, detail=_probe_detail)
    if healthy and (eng.get("name") or "").lower().startswith("opencode"):
        healthy, _oc_detail, _probe_error = _opencode_model_call_probe()
        _probe_detail.update(_oc_detail)
        if not healthy:
            return _probe_fail(eng, "model_not_found", version=version,
                               latency_ms=latency_ms, detail=_probe_detail,
                               error=_probe_error)
    out = {**eng, "version": version, "healthy": healthy,
           "probe_status": "ok" if healthy else "failed",
           "probe_latency": latency_ms,
           "probe_fail_class": "", "hard": False}
    if _probe_detail:
        out["probe_detail"] = _probe_detail
    if _probe_error:
        out["probe_error"] = _probe_error
    out.pop("probe_args", None)
    return out


def probe_local_engines(engines: list | None = None) -> list[dict]:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.engine.probe_local", {"entry": "probe_local"}), \
            feature_profile({"feature": "runtime.engine", "operation": "probe_local"}):
        return _probe_local_engines_impl(engines)


def _probe_local_engines_impl(engines: list | None = None) -> list[dict]:
    if engines is None:
        from src.domains.runtime.engine.executor import discover_backends
        engines = discover_backends()
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    engines = [e for e in (engines or [])
               if isinstance(e, dict)
               and not is_engine_excluded(e.get("name"), entry="probe_local")]
    from src.domains.runtime.engine.descriptor import get_registry as _reg
    engines = [
        {**e, "acp_probe": True}
        if e.get("installed") and _reg().probe_local_acp_deep_check(e.get("name"))
        else e
        for e in engines
    ]
    if not engines:
        return []
    _total_budget = _local_probe_total_budget()
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(len(engines), 8)) as ex:
        pending = {ex.submit(_probe_one, e): e for e in engines}
        try:
            for fut in as_completed(pending, timeout=_total_budget):
                try:
                    results.append(fut.result())
                except Exception:
                    results.append(_probe_fail(pending[fut], "exception"))
        except _CFTimeout:
            for fut, eng in pending.items():
                if not fut.done():
                    results.append(_probe_fail(
                        eng, "budget_timeout",
                        error=f"probe budget exceeded ({_total_budget}s)"))
    return results
