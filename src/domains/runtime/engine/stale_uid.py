from __future__ import annotations

import os
import threading
import time
from typing import Any, Iterable

from src.kernel.config import log

_LOCK = threading.Lock()
_REPORTS: dict[tuple[str, int], dict[str, Any]] = {}
# credential_id -> 心跳丢失分支最近一次 ERROR 时间戳（限频用）
_LOST_LOG_AT: dict[int, float] = {}
_LOST_TOTAL = 0
_MAX_REPORTS = 10000


def log_window_s() -> float:
    try:
        v = float(os.environ.get("GRAPE_STALE_UID_LOG_WINDOW", "3600"))
        return v if v > 0 else 3600.0
    except (TypeError, ValueError):
        return 3600.0


def retention_s() -> float:
    try:
        v = float(os.environ.get("GRAPE_STALE_UID_RETENTION", "86400"))
        return v if v > 0 else 86400.0
    except (TypeError, ValueError):
        return 86400.0


# prometheus 计数器（注册失败降级 None，不阻断请求路径；同名 Counter 重复
# 注册抛 ValueError 的历史教训见 runtime.py `_relay_total` 注释——本模块是唯一
# 定义点，tests 直接 import 本模块，不经第二处注册）。
#
# Issue #4000（合入 arch-weekly-11-ljt 后重新收敛）：本模块会在同一进程内被重新导入
# （tests/conftest.py 的 sys.modules 逐用例隔离），而 insight registry 由会话级夹具
# 提前载入、跨用例存活——第二次构造同名 collector 抛 DuplicateTimeseries，两个计数器
# 都被置 None 且逐条 WARNING 溢到相邻用例的 caplog 断言里。构造成功后把对象挂在
# registry 上做锚点，重导入直接复用同一个 collector：指标连续、告警不再复现。
_STALE_UID_ANCHOR = "_grape_runtime_v2_stale_uid_total"
_HEARTBEAT_LOST_ANCHOR = "_grape_runtime_v2_heartbeat_uid_lost_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public

    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter

    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception as _anchor_e:  # noqa: BLE001 - 只读 registry 时不设锚点，退化为原行为
        log.debug(f"obs counter anchor unavailable: {type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_stale_uid_total = None
_heartbeat_lost_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _stale_uid_total = _obs_counter(
        _STALE_UID_ANCHOR,
        "grape_runtime_v2_stale_uid_total",
        "v2 stale engine_uid occurrences by source (claim resolve / heartbeat)",
        ["source"])
except Exception as _e:  # noqa: BLE001
    _stale_uid_total = None
    log.warning(f"stale uid counter unavailable: {type(_e).__name__}: {_e}")
try:  # pragma: no cover
    _heartbeat_lost_total = _obs_counter(
        _HEARTBEAT_LOST_ANCHOR,
        "grape_runtime_v2_heartbeat_uid_lost_total",
        "v2 heartbeats whose engine_uids were all stale with no runtime_ids fallback (dropped)")
except Exception as _e2:  # noqa: BLE001
    _heartbeat_lost_total = None
    log.warning(f"heartbeat lost counter unavailable: {type(_e2).__name__}: {_e2}")


def _prune_locked(now: float) -> None:
    ttl = retention_s()
    expired = [k for k, v in _REPORTS.items() if now - v["last_seen"] > ttl]
    for k in expired:
        del _REPORTS[k]
    for cid in [c for c, ts in _LOST_LOG_AT.items() if now - ts > ttl]:
        del _LOST_LOG_AT[cid]
    if len(_REPORTS) > _MAX_REPORTS:
        oldest = sorted(_REPORTS.items(), key=lambda kv: kv[1]["last_seen"])
        for k, _ in oldest[:len(_REPORTS) - _MAX_REPORTS]:
            del _REPORTS[k]


def record_stale(uid: str, credential_id: int, source: str,
                 runtime_ids: Iterable[int] = ()) -> bool:
    key = (str(uid or "").strip().lower(), int(credential_id))
    now = time.time()
    with _LOCK:
        rec = _REPORTS.get(key)
        if rec is None:
            rec = {"uid": key[0], "credential_id": key[1], "count": 0,
                   "first_seen": now, "last_seen": now, "last_error_at": 0.0,
                   "sources": set(), "runtime_ids": set()}
            _REPORTS[key] = rec
        rec["count"] += 1
        rec["last_seen"] = now
        rec["sources"].add(str(source))
        for rid in (runtime_ids or ()):
            try:
                rid_i = int(rid)
            except (TypeError, ValueError):
                continue
            if rid_i > 0:
                rec["runtime_ids"].add(rid_i)
        _prune_locked(now)
        first_in_window = (now - rec["last_error_at"]) >= log_window_s()
        if first_in_window:
            rec["last_error_at"] = now
    if _stale_uid_total is not None:
        try:
            _stale_uid_total.labels(source=str(source)).inc()
        except Exception:  # noqa: BLE001
            pass
    return first_in_window


def record_and_log(uid: str, credential_id: int, source: str, message: str,
                   runtime_ids: Iterable[int] = ()) -> None:
    if record_stale(uid, credential_id, source, runtime_ids):
        log.error(message)


def record_heartbeat_lost(credential_id: int, message: str) -> None:
    global _LOST_TOTAL
    now = time.time()
    with _LOCK:
        _LOST_TOTAL += 1
        last = _LOST_LOG_AT.get(int(credential_id), 0.0)
        first_in_window = (now - last) >= log_window_s()
        if first_in_window:
            _LOST_LOG_AT[int(credential_id)] = now
        _prune_locked(now)
    if _heartbeat_lost_total is not None:
        try:
            _heartbeat_lost_total.inc()
        except Exception:  # noqa: BLE001
            pass
    if first_in_window:
        log.error(message)


def heartbeat_lost_count() -> int:
    with _LOCK:
        return _LOST_TOTAL


def reports_for_credential(credential_id: int, max_entries: int = 50) -> list[dict]:
    now = time.time()
    out: list[dict] = []
    with _LOCK:
        _prune_locked(now)
        for (_uid, cid), rec in _REPORTS.items():
            if cid != int(credential_id):
                continue
            out.append({"uid": _uid, "credential_id": cid, "count": rec["count"],
                        "first_seen": rec["first_seen"], "last_seen": rec["last_seen"],
                        "sources": sorted(rec["sources"]),
                        "runtime_ids": sorted(rec["runtime_ids"])})
    out.sort(key=lambda r: r["last_seen"], reverse=True)
    return out[:max_entries]


def clear() -> None:
    global _LOST_TOTAL
    with _LOCK:
        _REPORTS.clear()
        _LOST_LOG_AT.clear()
        _LOST_TOTAL = 0
