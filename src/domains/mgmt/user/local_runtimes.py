from __future__ import annotations

import copy
import threading

from src.kernel.host_identity import engine_host

_probe_cond = threading.Condition()
_probe_busy = False
_probe_gen = 0
_probe_outcomes: dict[int, tuple[BaseException | None, dict | None]] = {}


def probe_and_persist_local_runtimes() -> dict:
    from src.domains.runtime.public import local_engine_recognition_disabled
    if local_engine_recognition_disabled():
        return {"probed": [], "installed": []}

    global _probe_busy, _probe_gen
    with _probe_cond:
        if _probe_busy:
            target = _probe_gen + 1
            while _probe_gen < target:
                _probe_cond.wait()
            _err, _res = _probe_outcomes.get(target, (None, None))
            if _err is not None:
                raise _err
            return copy.deepcopy(_res or {"probed": [], "installed": []})
        target = _probe_gen + 1
        _probe_busy = True
    try:
        res = _probe_and_persist_once()
    except BaseException as exc:
        _finish_probe(target, exc, None)
        raise
    _finish_probe(target, None, res)
    return res


def _finish_probe(target: int, exc, res) -> None:
    global _probe_busy, _probe_gen, _probe_outcomes
    with _probe_cond:
        _probe_gen = target
        _probe_outcomes[target] = (exc, res)
        for _k in [k for k in _probe_outcomes if k < target - 4]:
            _probe_outcomes.pop(_k, None)
        _probe_busy = False
        _probe_cond.notify_all()


def _probe_and_persist_once() -> dict:
    from src.domains.runtime.public import discover_runtimes
    from src.domains.runtime.public import probe_local_engines
    from src.domains.runtime.public import scan_local_skills_with_detail
    from src.domains.runtime.public import local_engine_exclusion_active
    from src.domains.mgmt.user import db as user_db

    probed = probe_local_engines(discover_runtimes())
    installed = [r for r in probed if r.get("installed")]

    for r in installed:
        _name = (r.get("name") or "").strip().lower()
        r["local_skills_detail"] = scan_local_skills_with_detail(_name)
        r["local_skills"] = [s["name"] for s in r["local_skills_detail"]]

    if probed or local_engine_exclusion_active():
        user_db.save_agent_runtimes(probed, host_name=engine_host())
    return {"probed": probed, "installed": installed}
