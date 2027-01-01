from src.kernel.audit.decorators import audited

import asyncio, collections, contextlib, hashlib, json, os, threading, time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, NoReturn, Union
from fastapi import APIRouter, HTTPException, Depends, Request, Query
from src.kernel.db_errors import DB_ERRORS
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, create_model, field_validator, model_validator
from src.kernel.policy_metrics import POLICY_METRIC_KEYS
from src.api.deps import (require_no_session_token,
                           require_no_session_token_or_admin,
                           require_org_member, require_platform_admin,
                           require_runtime_owner_or_admin,
                           require_runtime_read, require_runtime_visible,
                           get_current_user_or_api_key)
from src.api.auth_caps import is_worker_or_api_key
from src.domains.runtime.engine.health import apply_runtime_state
from src.kernel.background import spawn_background
from src.kernel.config import log
from src.kernel.domain_db import cursor as _domain_cursor
from src.domains.runtime.engine import stale_uid as _stale_uid

from src.domains.runtime.routes.runtime_id_validation import RuntimeIdGuardRoute

_POLICY_NODE_METRICS_DEGRADED_WARNED = False

from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate

from src.kernel.time_utils import normalize_event_time
from src.kernel.session_manager import db, db_lock
from src.kernel.sandbox_states import (
    ABNORMAL_TERMINAL_SANDBOX_STATES, KILL_RETRY_SANDBOX_STATES, LIVE_SANDBOX_STATES,
)
from src.domains.runtime.engine import service
from src.domains.runtime.engine.dispatch_block_keys import (
    fallback_presentation as _dispatch_block_fallback)
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as AGENT_TAGS, _PRIO_GLOBAL
from src.domains.runtime.engine.role_caps import _DEFAULT_MAX_CONCURRENT
from src.domains.runtime.engine.probe_defaults import resolve_probe_interval_seconds
from src.domains.runtime.task_access import (
    engine_visible, ensure_session_runtime_read, ensure_task_access,
    ensure_task_user_access, load_user_visibility, task_visible,
)
from src.domains.runtime.engine.health import apply_runtime_state, parse_dt
from src.domains.runtime.db_read import runtime_read

_PROBE_SPAWN_FAIL_TRIP = max(1, int(os.environ.get("RUNTIME_PROBE_SPAWN_FAIL_TRIP", "50")))

try:
    _FALLBACK_TASK_SCAN_LIMIT = max(1, int(os.environ.get("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT", "500")))
except (TypeError, ValueError):
    _FALLBACK_TASK_SCAN_LIMIT = 500
    log.warning("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT bad value %r, fallback to 500",
                os.environ.get("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT"))

from src.kernel import db_registry as _dbreg


_ENV_VIS_MAX_KEYS = 40
# 上报里键序不可控：截断前必须先保住判据字段（否则垃圾键会把 verdict 挤出 JSON）
_ENV_VIS_KEEP_KEYS = ("verdict", "backend", "channel", "channel_ok", "ready", "at", "missing", "extra", "warning")
_ENV_VIS_MAX_STR = 200
_ENV_VIS_MAX_LIST_ITEMS = 20
_ENV_VIS_MAX_ITEM_LEN = 60


def _coerce_env_vis_value(v):
    if isinstance(v, (bool, int, float)) or v is None:
        return v
    if isinstance(v, str):
        return v[:_ENV_VIS_MAX_STR]
    if isinstance(v, (list, tuple)):
        return [str(i)[:_ENV_VIS_MAX_ITEM_LEN] for i in list(v)[:_ENV_VIS_MAX_LIST_ITEMS]]
    return str(v)[:_ENV_VIS_MAX_STR]


def _shrink_env_visibility(ev: dict) -> dict:
    ev = ev or {}
    out: dict = {}
    for _k in _ENV_VIS_KEEP_KEYS:
        if _k in ev:
            out[_k] = _coerce_env_vis_value(ev[_k])
    for k, v in ev.items():
        if k in out:
            continue
        if len(out) >= _ENV_VIS_MAX_KEYS:
            break
        out[k] = _coerce_env_vis_value(v)
    return out


@contextlib.contextmanager
def _runtime_cursor():
    if _dbreg.uses_own_dsn("runtime"):
        conn = _dbreg.new_connection("runtime", autocommit=True)
        try:
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"runtime 独立连接关闭失败: {_ce}")
        return
    from src.kernel import session_manager as _sm
    with _sm.db_lock:
        yield _sm.db.cursor()

def _register_healthy_guard(c, rid: int, reported: bool) -> int:
    try:
        row = c.execute(
            "SELECT healthy, probe_status, probe_last FROM agent_runtimes WHERE id=?",
            (rid,)).fetchone()
        if not row:
            return 1 if reported else 0
        cur_healthy, probe_status, probe_last = (row[0] or 0), (row[1] or ""), (row[2] or "")
        if reported or not cur_healthy:
            return 1 if reported else 0
        if (probe_status or "").strip().lower() != "ok":
            return 0
        _window = _resolve_probe_fresh_window()
        try:
            _last = datetime.fromisoformat(probe_last)
            if _last.tzinfo is None:
                _last = _last.replace(tzinfo=timezone.utc)
            fresh = (datetime.now(timezone.utc) - _last).total_seconds() <= _window
        except Exception:
            fresh = False
        if fresh:
            log.info(f"register healthy-guard: runtime={rid} probe ok within {_window}s, "
                     f"keep healthy=1 (transient ACP check downgrade suppressed)")
            return 1
        return 0
    except Exception as _ge:
        log.warning(f"register healthy-guard failed (runtime={rid}): {_ge}")
        return 1 if reported else 0




def seed_role_caps_from_declared(c, rid: int, declared=None, user_set=None) -> list:
    try:
        if declared is None or user_set is None:
            row = c.execute(
                "SELECT ifnull(role_tags,''), ifnull(tags_user_set,0) FROM agent_runtimes WHERE id=?",
                (rid,)).fetchone()
            if not row:
                return []
            if declared is None:
                try:
                    _p = json.loads(row[0] or "[]")
                    declared = _p if isinstance(_p, list) else []
                except Exception:
                    declared = []
            if user_set is None:
                user_set = row[1] or 0
        if user_set:
            return []
        tags = [str(t).strip().lower() for t in (declared or []) if str(t).strip()]
        tags = [t for t in dict.fromkeys(tags) if t in AGENT_TAGS]
        if not tags:
            return []
        rows = c.execute(
            "SELECT tag, enabled FROM engine_capabilities WHERE runtime_id=?", (rid,)).fetchall()
        cur_roles = []
        for _t, _e in rows:
            _t = str(_t or "").strip().lower()
            if _t == "all" or _t in AGENT_TAGS:
                cur_roles.append((_t, int(_e or 0)))
        if not cur_roles:
            pass
        elif cur_roles != [("all", 1)]:
            return []
        else:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag='all'", (rid,))
        _now = datetime.now(timezone.utc).isoformat()
        _rows_sql = " UNION ALL ".join(
            "SELECT ? AS runtime_id, ? AS tag, %d AS max_concurrent, %d AS priority,"
            " 1 AS enabled, ? AS created_at, ? AS updated_at"
            % (_DEFAULT_MAX_CONCURRENT, _PRIO_GLOBAL) for _t in tags)
        c.execute(
            "INSERT INTO engine_capabilities "
            "(runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
            "SELECT runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at"
            " FROM (" + _rows_sql + ") AS _seed_rows WHERE NOT EXISTS ("
            "  SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND tag IN ("
            + ",".join("?" * (len(AGENT_TAGS) + 1)) + "))",
            tuple(v for _t in tags for v in (rid, _t, _now, _now))
            + (rid, "all", *sorted(AGENT_TAGS)))
        log.info(f"role caps seeded: rid={rid} tags={tags} (declared role_tags)")
        return tags
    except Exception as _se:
        log.warning(f"role caps seed failed (runtime={rid}): {_se}")
        return []


router = APIRouter(prefix="/api/runtime", tags=["runtime"],
                   route_class=RuntimeIdGuardRoute)

_PKG_DOWNLOAD_LIMIT = int(os.environ.get("PKG_DOWNLOAD_MAX_CONCURRENT", "5"))
_pkg_download_count = 0
_pkg_download_lock = threading.Lock()



_CRED_REJECT_STATE: dict = {}
_CRED_REJECT_LOCK = threading.Lock()
_CRED_REJECT_LAST_PRUNE = 0.0
_CRED_REJECT_METRICS = None
_CRED_REJECT_METRICS_LOCK = threading.Lock()
_CRED_REJECT_METRIC_SERIES: dict = {}
_CRED_REJECT_METRIC_LAST_PRUNE = 0.0
_CRED_REJECT_METRIC_LOCK = threading.Lock()


def _cred_reject_threshold() -> int:
    try:
        _v = int(os.environ.get("RUNTIME_CRED_REJECT_ALARM_THRESHOLD", "5"))
        return _v if 1 <= _v <= 10000 else 5
    except (TypeError, ValueError):
        return 5


def _cred_reject_max_keys() -> int:
    try:
        _v = int(os.environ.get("RUNTIME_CRED_REJECT_MAX_KEYS", "2048"))
        return _v if 1 <= _v <= 100000 else 2048
    except (TypeError, ValueError):
        return 2048


def _cred_reject_metric_series_max() -> int:
    try:
        _v = int(os.environ.get("RUNTIME_CRED_REJECT_MAX_SERIES", "500"))
        return _v if 1 <= _v <= 100000 else 500
    except (TypeError, ValueError):
        return 500


def _cred_reject_prune_interval(window: float) -> float:
    return max(60.0, window / 10.0)


def _prune_cred_reject_state(now_ts: float, window: float) -> None:
    global _CRED_REJECT_LAST_PRUNE
    if not _CRED_REJECT_STATE:
        _CRED_REJECT_LAST_PRUNE = now_ts
        return
    _max = _cred_reject_max_keys()
    if (len(_CRED_REJECT_STATE) < _max
            and (now_ts - _CRED_REJECT_LAST_PRUNE) < _cred_reject_prune_interval(window)):
        return
    _CRED_REJECT_LAST_PRUNE = now_ts
    for _k in [k for k, s in _CRED_REJECT_STATE.items()
               if (now_ts - s.get("last_seen", 0.0)) > window]:
        _CRED_REJECT_STATE.pop(_k, None)
    while len(_CRED_REJECT_STATE) >= _max:
        _oldest = next(iter(_CRED_REJECT_STATE), None)
        if _oldest is None:
            break
        _CRED_REJECT_STATE.pop(_oldest, None)


def _cred_metric_ip_bucket(ip: str) -> str:
    try:
        import ipaddress
        _a = ipaddress.ip_address(ip)
        _p = 24 if _a.version == 4 else 48
        return str(ipaddress.ip_network(f"{_a}/{_p}", strict=False))
    except (ValueError, TypeError):
        return "unknown"


def _cred_metric_series_remove(key: tuple) -> None:
    _m = _CRED_REJECT_METRICS
    if _m is None:
        return
    try:
        _ipb, _hb, _d = key
        _m.remove(_ipb, _hb, _d)
    except Exception as _me:
        log.debug(f"credential reject metric remove skipped: {_me}")


def _cred_metric_series_prune(now_ts: float, window: float) -> None:
    global _CRED_REJECT_METRIC_LAST_PRUNE
    if not _CRED_REJECT_METRIC_SERIES:
        _CRED_REJECT_METRIC_LAST_PRUNE = now_ts
        return
    if (now_ts - _CRED_REJECT_METRIC_LAST_PRUNE) < _cred_reject_prune_interval(window):
        return
    _CRED_REJECT_METRIC_LAST_PRUNE = now_ts
    for _k in [k for k, ts in _CRED_REJECT_METRIC_SERIES.items()
               if (now_ts - ts) > window]:
        _CRED_REJECT_METRIC_SERIES.pop(_k, None)
        _cred_metric_series_remove(_k)


def _cred_metric_labels(ip: str, hash8: str, diag: str,
                        now_ts: float | None = None) -> tuple[str, str, str]:
    import time as _time
    _now = _time.time() if now_ts is None else float(now_ts)
    _ipb = _cred_metric_ip_bucket(ip)
    _hb = (hash8 or "")[:2].lower() or "unknown"
    _d = (diag or "").strip().lower()
    if _d not in ("revoked", "unknown"):
        _d = "other"
    _key = (_ipb, _hb, _d)
    with _CRED_REJECT_METRIC_LOCK:
        if _key in _CRED_REJECT_METRIC_SERIES:
            _CRED_REJECT_METRIC_SERIES[_key] = _now
            return _ipb, _hb, _d
        if len(_CRED_REJECT_METRIC_SERIES) >= _cred_reject_metric_series_max():
            _cred_metric_series_prune(_now, _cred_reject_window())
        if len(_CRED_REJECT_METRIC_SERIES) >= _cred_reject_metric_series_max():
            return "overflow", "overflow", _d
        _CRED_REJECT_METRIC_SERIES[_key] = _now
    return _ipb, _hb, _d


def _cred_reject_window() -> float:
    try:
        _v = float(os.environ.get("RUNTIME_CRED_REJECT_ALARM_WINDOW", "600"))
        return _v if _v > 0 else 600.0
    except (TypeError, ValueError):
        return 600.0


def _cred_reject_metrics():
    global _CRED_REJECT_METRICS
    if _CRED_REJECT_METRICS is not None:
        return _CRED_REJECT_METRICS
    with _CRED_REJECT_METRICS_LOCK:
        if _CRED_REJECT_METRICS is None:
            try:
                from prometheus_client import Counter
                from src.domains.insight.observability import registry as _obs_registry
                _CRED_REJECT_METRICS = Counter(
                    "grape_runtime_credential_rejected_total",
                    "Runtime credential rejections at auth, labeled by normalized ip "
                    "bucket, token hash bucket and credential diagnosis.",
                    ["ip_bucket", "hash_bucket", "diag"], registry=_obs_registry)
            except Exception as _me:
                log.debug(f"credential reject prometheus wiring skipped: {_me}")
                return None
    return _CRED_REJECT_METRICS


def _record_credential_rejection(ip: str, hash8: str, diag: str, now_ts: float | None = None,
                                  *, credential_id: int = 0, cred_hint: str = "",
                                  device_name: str = "", engines: list | None = None,
                                  runtime_ids: list | None = None,
                                  candidate_engines: list | None = None,
                                  token_hash: str = "") -> dict:
    """滑动窗口计数 + 阈值聚合告警（双层抑制 + 归因字段，Issue #7375）。

    返回 `{"count_in_window": int, "burst_alarm": bool}`——`burst_alarm=True` 表示本次
    恰好触发一条聚合 ERROR。两层抑制：

    - 第一层（既有）：per-master 进程内 (ip, hash8) 每窗口至多一条；
    - 第二层（Issue #7375）：仅对墓碑命中 hash（diag=revoked_deleted）经 insight 墓碑表
      `last_burst_alarm_at` 行内 CAS，同 hash 24h 全局一条（跨 master 单赢家）。
      键空间有界：墓碑行只能由登录态 revoke 写入，公网 token 洪泛借不到这层键。

    墓碑/抑制/指标任何失败都不得吞掉告警或改变 401（红线）：第二层异常按放行处理。
    """
    import time as _time
    _now = _time.time() if now_ts is None else float(now_ts)
    _window = _cred_reject_window()
    _threshold = _cred_reject_threshold()
    _count = 0
    _due = False
    with _CRED_REJECT_LOCK:
        _st = _CRED_REJECT_STATE.get((ip, hash8))
        if _st is None:
            _prune_cred_reject_state(_now, _window)
            _st = {"events": collections.deque(maxlen=max(_threshold + 16, 32)),
                   "last_alarm": 0.0, "last_seen": _now}
            _CRED_REJECT_STATE[(ip, hash8)] = _st
        _st["last_seen"] = _now
        _events = _st["events"]
        while _events and (_now - _events[0]) > _window:
            _events.popleft()
        _events.append(_now)
        _count = len(_events)
        if _count >= _threshold and (_now - _st["last_alarm"]) >= _window:
            _st["last_alarm"] = _now
            _due = True
    _m = _cred_reject_metrics()
    if _m:
        _ipb, _hb, _d = _cred_metric_labels(ip, hash8, diag, now_ts=_now)
        try:
            _m.labels(ip_bucket=_ipb, hash_bucket=_hb, diag=_d).inc()
        except Exception as _me:
            log.debug(f"credential reject metric inc failed: {_me}")
    if _due and diag == "revoked_deleted" and token_hash:
        try:
            from src.domains.insight.public import burst_alarm_accept as _burst_accept
            if not _burst_accept(token_hash):
                _due = False
        except Exception as _se:
            log.debug(f"credential reject burst suppress skipped: {_se}")
    if _due:
        _attr = ""
        if credential_id:
            _attr += f" credential={credential_id}"
        if device_name:
            _attr += f" device_name={_log_safe(device_name, 80)}"
        if runtime_ids:
            _attr += f" runtime_ids={list(runtime_ids)}"
        if engines:
            _attr += f" engines={list(engines)}"
        if cred_hint:
            _attr += f" {_log_safe(cred_hint, 200)}"
        if candidate_engines:
            _attr += f" candidate_engines={candidate_engines}"
        log.error(
            f"runtime credential rejected burst: {_count} rejection(s) within {_window:.0f}s "
            f"from ip={ip} hash={hash8} diag={diag}{_attr} — likely a revoked/rotated credential "
            f"still retrying register/heartbeat on one worker; re-issue it on the console "
            f"(device/credential matched by hash prefix) or stop that worker")
    return {"count_in_window": _count, "burst_alarm": _due}


def _log_safe(value, limit: int) -> str:
    return "".join(ch for ch in str(value or "") if ch.isprintable())[:limit]


def _request_body_fields(request: Request) -> tuple[str, list, list]:
    _device, _engines, _rids = "", [], []
    try:
        import json as _json
        _raw = getattr(request, "_body", None)
        if not _raw:
            return _device, _engines, _rids
        _bd = _json.loads(_raw if isinstance(_raw, (str, bytes)) else "")
        if not isinstance(_bd, dict):
            return _device, _engines, _rids
        _device = _log_safe(_bd.get("device_name"), 80)
        _engines = [_log_safe((r or {}).get("name"), 64)
                    for r in (_bd.get("runtimes") or [])[:8]
                    if isinstance(r, dict) and (r or {}).get("name")][:8]
        _rids = [x for x in (_bd.get("runtime_ids") or [])[:8]
                 if isinstance(x, int)][:8]
    except Exception as _be:
        log.debug(f"credential reject body fields skipped: {_be}")
    return _device, _engines, _rids


def _credential_row_by_hash(h: str):
    with _dbreg.read_cursor_for("runtime") as c:
        c.execute("SELECT id, name, device_name, status FROM runtime_credentials "
                  "WHERE token_hash=?", (h,))
        return c.fetchone()


def _credential_reject_diag(row, tombstone: dict | None = None) -> tuple[str, str, list]:
    """由**已查出的**凭据行构造拒绝诊断：返回 (diag, cred_hint, candidate_engines)。

    - 未命中（row=None）→ 先反查 insight 墓碑（Issue #7375，调用方已完成查询并传入
      `tombstone`）：命中 → `diag=revoked_deleted`，带出吊销时快照的凭据 id/name/
      device_name——凭据被吊销（物理删除）与 token 抄错从此可分。无墓碑/查询失败 →
      `diag=unknown`（token 抄错或从未签发）。
    - 命中非 active 行 → `diag=revoked`，带出凭据 id/name/device_name 与其引擎行
      （id+name，运维对表引擎）；命中的 status 其它值原样带出。
    - 引擎行只在命中凭据时才查一次（未知 token 的洪泛不会额外打库）；
      墓碑命中时引擎行已随吊销级联删除，不再回查。
    """
    if not row:
        if tombstone:
            _tb_id = int(tombstone.get("credential_id") or 0)
            _hint = (f"cred id={_tb_id} name={tombstone.get('name')!r} "
                     f"device={_log_safe(tombstone.get('device_name'), 80) or '-'} "
                     f"status=deleted(revoked)")
            return "revoked_deleted", _hint, []
        return "unknown", "", []
    try:
        _status = (row[3] or "").strip().lower() or "unknown"
        _hint = (f"cred id={row[0]} name={row[1]!r} device={_log_safe(row[2], 80) or '-'} "
                 f"status={row[3]}")
        with _dbreg.read_cursor_for("runtime") as c:
            c.execute("SELECT id, name FROM agent_runtimes WHERE credential_id=? "
                      "ORDER BY id LIMIT 8", (row[0],))
            _engines = [[e[0], e[1]] for e in c.fetchall()]
        return _status, _hint, _engines
    except Exception as _de:
        log.debug(f"credential reject diagnosis skipped: {_de}")
        return "unknown", "", []


def _credential_reject_fields(request: Request, token: str, hash8: str, row=None,
                              diag_override: str | None = None,
                              token_hash: str = "",
                              tombstone: dict | None = None) -> str:
    """拒绝留痕的 #3878 定位字段串（**不写日志**，由 `_reject_credential` 并入摘要）。

    顺带把本次拒绝计入 (ip, hash8) 滑动窗口与 Prometheus 计数——指标/告警独立于
    #4347 的日志节流，被摘要抑制掉的拒绝仍在计数里可见（burst 阈值照常出声）。
    `row` 为 `_auth_credential` 已查出的凭据行（同一次查询复用，不重复打库）；
    `tombstone` 为 row=None 时 insight 墓碑反查结果（Issue #7375，调用方查好传入，
    diag=revoked_deleted 的唯一来源）；`token_hash` 供跨 master 24h 持久抑制层寻键。
    """
    ip = _client_ip(request)
    ua = (request.headers.get("User-Agent", "") or "")[:120]
    device_name, engines, runtime_ids = _request_body_fields(request)
    if diag_override is None:
        diag, cred_hint, cand_engines = _credential_reject_diag(row, tombstone=tombstone)
    else:
        diag, cred_hint, cand_engines = diag_override, "", []
    _cred_attr_id = int(row[0]) if row else int((tombstone or {}).get("credential_id") or 0)
    try:
        _record_credential_rejection(
            ip, hash8, diag, credential_id=_cred_attr_id, cred_hint=cred_hint,
            device_name=device_name, engines=engines, runtime_ids=runtime_ids,
            candidate_engines=cand_engines, token_hash=token_hash)
    except Exception as _me:
        log.debug(f"credential reject metric/count skipped: {_me}")
    if diag_override == "bad_prefix":
        cred_part = "reason=not_rta_credential"
    else:
        cred_part = cred_hint or "cred=unknown(no row for this hash)"
    try:
        from src.domains.insight.public import token_fingerprint
        fp = token_fingerprint(token) if token else "-"
    except Exception:
        fp = "-"
    method = (request.method or "").upper()
    _path = request.url.path if request.url else ""
    try:
        from src.domains.insight.public import clean_runtime_credential_path
        _path = clean_runtime_credential_path(_path)
    except Exception:
        pass
    if diag_override == "bad_prefix":
        reason = "bad_prefix"
    elif row is None:
        reason = "not_found"
    else:
        reason = "inactive"
    _cred_id = int(row[0]) if row else 0
    _cred_status = str(row[3] or "") if row else ""
    fields = (f" fp={fp} ip={ip} method={method} path={_path}"
              f" cred_id={_cred_id or '-'} status={_cred_status or 'none'} reason={reason}"
              f" hash={hash8} ua={ua!r}"
              f" device_name={device_name or '-'} engines={engines} runtime_ids={runtime_ids}"
              f" {cred_part}")
    if cand_engines:
        fields += f" candidate_engines={cand_engines}"
    return fields


def _reject_credential(request: Request, ip: str, token: str, row, hash8: str,
                       diag_override: str | None, detail_401: dict,
                       token_hash: str = "") -> NoReturn:
    """401 拒绝统一出口：Issue #4347 预算/封禁 + Issue #3878 定位字段与聚合告警。

    两条既有能力**合成一条 WARNING**：
    - #4347 侧：计入 IP 失败预算（>10/min → 429 + Retry-After；>60/h → 短期封禁），
      拒绝日志每 IP 每 60s 至多一条摘要（窗口累计次数 / 首末时间 / prefix / endpoint
      集合），保留 `runtime credential rejected` 前缀兼容既有 Loki/Grafana 检索；
    - #3878 侧：摘要追加 hash 前 8 位 / UA / device_name / 引擎名 / runtime_ids /
      候选凭据诊断与引擎行，并按 (ip, hash8) 做滑动窗口聚合告警与 Prometheus 计数。
    同一事件只写一条：分别写两条既破坏 #3878 复审要求的「拒绝日志恰好一条」，也会把
    #4347 刚压下去的 741 条/小时刷屏重新放大。

    `hash8` 由调用方给定（真实凭据取 sha256 前 8 位；非 `rta_` 前缀固定 `badprefix`，
    不拿任意字符串当聚合/指标标签，避免键空间无界）。

    Issue #7375（撤销归因 + 收口信号，全部 best-effort、**401 语义不变**）：
    - `row=None` 且带 `token_hash` 时先反查 insight 墓碑（吊销=物理删除，行没了但
      hash 快照还在）：命中 → `diag=revoked_deleted`、日志/台账带出凭据与设备，
      并在 `detail_401` 增嵌 `credential_signal`（code=credential_revoked_deleted +
      credential_id）——`code:401` 与 message 原样保留，旧消费方零感知；
      新版 worker 识别该信号后立即 retire（不等 5 轮）。
    - 墓碑查询/写入任何失败都回落 unknown / 不加信号：观测缺位绝不改变 401 返回。
    """
    _tombstone = None
    if row is None and diag_override is None and token_hash:
        try:
            from src.domains.insight.public import lookup_tombstone as _lookup_tb
            _tombstone = _lookup_tb(token_hash)
        except Exception as _te:
            log.debug(f"credential reject tombstone lookup skipped: {_te}")
    if diag_override == "bad_prefix":
        reason = "bad_prefix"
    elif row is None:
        reason = "not_found"
    else:
        reason = "inactive"
    credential_id = int(row[0]) if row else int((_tombstone or {}).get("credential_id") or 0)
    credential_status = (str(row[3] or "") if row
                         else ("deleted" if _tombstone else ""))
    if _tombstone and isinstance(detail_401, dict) and "credential_signal" not in detail_401:
        detail_401 = {**detail_401,
                      "credential_signal": {"code": "credential_revoked_deleted",
                                            "credential_id": credential_id}}
    method = (request.method or "").upper()
    ip_log = _client_ip(request)
    _path = request.url.path if request.url else ""
    _record = None
    fp = "none"
    try:
        from src.domains.insight.public import (
            clean_runtime_credential_ip,
            clean_runtime_credential_path,
            record_runtime_credential_reject,
            token_fingerprint,
        )
        ip_log = clean_runtime_credential_ip(ip_log)
        _path = clean_runtime_credential_path(_path)
        fp = token_fingerprint(token) if token else "none"
        _record = record_runtime_credential_reject
    except Exception as _ie:
        log.debug(f"runtime credential reject diagnostics unavailable: {_ie}")
    fields = _credential_reject_fields(request, token, hash8, row, diag_override,
                                       token_hash=token_hash, tombstone=_tombstone)
    if credential_id:
        try:
            from src.domains.runtime.public import record_credential_reject_state
            record_credential_reject_state(credential_id, reason)
        except Exception as _se:
            log.warning(f"credential reject state persist failed: "
                        f"{type(_se).__name__}: {_se}")
    outcome = auth_failure_gate.record_failure(ip, fp, request.url.path)
    if outcome.log_line:
        log.warning(outcome.log_line + fields)
    if _record is not None:
        try:
            _record(token=token, ip=ip_log, method=method, path=_path, reason=reason,
                    credential_id=credential_id, credential_status=credential_status)
        except Exception as _le:
            log.debug(f"runtime credential reject ledger skipped: {_le}")
    if outcome.retry_after:
        raise _auth_throttled_exc(outcome.retry_after, ban_key=ip,
                                  peer=_peer_ip(request))
    raise HTTPException(status_code=401, detail=detail_401)


def _auth_credential(request: Request) -> int:
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    ip = _auth_failure_key(request)
    _banned = auth_failure_gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned, ban_key=ip, peer=_peer_ip(request))
    if not token:
        try:
            log.debug(f"runtime credential rejected: anonymous request ip={_client_ip(request)}")
        except Exception:
            pass
        raise HTTPException(status_code=401,
                            detail={"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "invalid runtime credential"})
    if not token.startswith("rta_"):
        _reject_credential(request, ip, token, None, "badprefix", "bad_prefix",
                           {"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "invalid runtime credential"})
    h = hashlib.sha256(token.encode()).hexdigest()
    row = _credential_row_by_hash(h)
    if row and (row[3] or "") == "active":
        return row[0]
    _reject_credential(request, ip, token, row, h[:8], None,
                       {"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "runtime credential revoked or not found"},
                       token_hash=h)


@dataclass
class CredentialContext:
    id: int
    scope: str
    owner_name: str
    owner_id: str
    repo_key: str


def _require_credential_ctx(request: Request) -> CredentialContext:
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    ip = _auth_failure_key(request)
    _banned = auth_failure_gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned, ban_key=ip, peer=_peer_ip(request))
    if not token:
        try:
            log.debug(f"runtime credential rejected: anonymous request ip={_client_ip(request)}")
        except Exception:
            pass
        raise HTTPException(status_code=401,
                            detail={"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "invalid runtime credential"})
    if not token.startswith("rta_"):
        _reject_credential(request, ip, token, None, "badprefix", "bad_prefix",
                           {"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "invalid runtime credential"})
    h = hashlib.sha256(token.encode()).hexdigest()
    # runtime_credentials 归运行域：走域感知只读游标（单库/测试回落主库，三库走 runtime 连接）。
    with _dbreg.read_cursor_for("runtime") as c:
        c.execute(
            "SELECT id, scope, owner_name, owner_id, repo_key "
            "FROM runtime_credentials WHERE token_hash=? AND status='active'", (h,))
        row = c.fetchone()
    _ua_id = None
    if row and (row[1] or "").strip().lower() == "user" and (row[2] or ""):
        try:
            from src.domains.mgmt import public as _mg_ua
            _ua_id = _mg_ua.active_account_id_by_username(row[2]) or None
        except Exception as _e_ua:  # noqa: BLE001
            log.warning(f"whoami ctx: owner id resolution failed ({_e_ua})")
    if row:
        row = (row[0], row[1], row[2], row[3], row[4], _ua_id)
    if not row:
        _diag_row = _credential_row_by_hash(h)
        _reject_credential(request, ip, token, _diag_row, h[:8], None,
                           {"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "runtime credential revoked or not found"},
                           token_hash=h)
    _scope = (row[1] or "global").strip().lower()
    if _scope == "user" and row[5]:
        _owner_id = str(row[5])
    else:
        _owner_id = row[3] or ""
    return CredentialContext(
        id=row[0],
        scope=_scope,
        owner_name=row[2] or "",
        owner_id=_owner_id,
        repo_key=row[4] or "",
    )


def _valid_ip_literal(value: str) -> str:
    try:
        import ipaddress
        return str(ipaddress.ip_address((value or "").strip()))
    except (ValueError, TypeError):
        return ""


def _cred_trusted_proxies() -> list:
    from src.kernel.provider import get_mgmt_service as _get_mgmt_service

    try:
        return list(_get_mgmt_service().trusted_proxies() or [])
    except Exception:
        return []


def _resolve_contract_client_ip(request: Request) -> str:
    from src.kernel.provider import get_mgmt_service as _get_mgmt_service

    peer = request.client.host if request.client else ""
    try:
        return _get_mgmt_service().resolve_client_ip(
            peer or "",
            request.headers.get("X-Forwarded-For", "") or "",
            request.headers.get("X-Grape-Proxy-Mark", "") or "")
    except Exception:
        return peer


def _client_ip(request: Request) -> str:
    return _valid_ip_literal(_resolve_contract_client_ip(request)) or "unknown"


def _peer_ip(request: Request) -> str:
    host = request.client.host if request.client else ""
    return _valid_ip_literal(host) or host


def _auth_failure_key(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if not peer:
        return ""
    if not _valid_ip_literal(peer):
        return peer
    return _valid_ip_literal(_resolve_contract_client_ip(request)) or _valid_ip_literal(peer)


def _auth_throttled_exc(retry_after: int, ban_key: str = "", peer: str = "") -> HTTPException:
    detail = {"code": 429,
              "message": "too many runtime auth failures from this address, retry later",
              "retry_after": retry_after}
    if ban_key:
        detail["ban_key"] = ban_key
    if peer:
        detail["peer"] = peer
    return HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(retry_after)})


class RuntimeRegBody(BaseModel):
    device_name: str = ""
    cli_version: str = ""
    runtimes: list[dict] = []
    local_skills: list[dict] = []
    instance_id: str = ""
    host_name: str = ""
    workdir: str = ""
    pid: int = 0
    spec: str = ""
    max_concurrent: int | None = None


class RuntimeInfo(BaseModel):
    name: str
    version: str = ""
    healthy: bool = True


class LogLineBody(BaseModel):
    ts: str = ""
    level: str = ""
    message: str = ""
    task_id: str = ""
    runtime_id: int = 0


class _HeartbeatBodyBase(BaseModel):

    runtime_ids: list[int] = []
    upgrading: bool | None = None
    upgrade_status: dict | None = None
    cpu_percent: float | None = None
    memory_percent: float | None = None
    disk_percent: float | None = None
    disk_avail_bytes: int | None = None
    disk_total_bytes: int | None = None
    disk_inode_avail: int | None = None
    disk_inode_total: int | None = None
    tmp_percent: float | None = None
    bandwidth_percent: float | None = None
    bandwidth_mbps: float | None = None
    load_avg: str | None = None
    spec: str = ""
    mem_available_mb: int | None = None
    busy_slots: int | None = None
    max_concurrent: int | None = None
    acp_state_db_bytes: float = 0.0
    acp_state_db_cleanup_counts: str = ""
    acp_state_db_bytes_freed_total: float = 0.0
    acp_resume_skipped_total: int = 0
    tmp_janitor_removed_items_total: int | None = None
    tmp_janitor_removed_bytes_total: float | None = None
    # 会话临时根空间预检累计量（回退/高占用/启动前阻断）。None=本次心跳
    # 未上报，不覆盖旧值。
    session_tmpdir_space_fallback_total: int | None = None
    session_tmpdir_high_usage_total: int | None = None
    session_tmpdir_unavailable_total: int | None = None
    # codearts per-task 数据目录残留
    # （最近一轮 sweeper 扫描值）。None=本次心跳没上报，不覆盖旧值。
    codearts_tasks_residual_dirs: int | None = None
    codearts_tasks_residual_bytes: float | None = None
    opencode_state_db_bytes: float | None = None
    opencode_state_db_wal_bytes: float | None = None
    opencode_state_db_total_bytes: float | None = None
    opencode_state_db_growth_bytes: float | None = None
    opencode_state_db_cleanup_counts: str | None = None
    opencode_state_db_bytes_freed_total: float | None = None
    opencode_state_db_cleanup_failed_total: int | None = None
    probe_failure_reason_counts: str | None = None
    proc_orphan_removed_total: int | None = None
    proc_orphan_kept_total: int | None = None
    proc_orphan_escalated_total: int | None = None
    proc_orphan_failed_total: int | None = None
    vcs_legacy_auth_failures_401: int | None = None
    vcs_legacy_auth_failures_403: int | None = None
    log_lines: list[LogLineBody] = []
    probe_results: dict = {}
    instance_id: str = ""
    device_name: str = ""
    host_name: str = ""
    workdir: str = ""
    pid: int = 0
    capabilities: dict | list | None = None
    worker_version: str = ""


HeartbeatBody = create_model(
    "HeartbeatBody",
    __base__=_HeartbeatBodyBase,
    __doc__=_HeartbeatBodyBase.__doc__,
    **{metric_key: (int | None, None) for metric_key in POLICY_METRIC_KEYS},
)


def _merge_workspace_identity(task: dict, identity: dict | None) -> bool:
    if not isinstance(identity, dict) or not identity:
        return False
    _seq = (task or {}).get("event_seq")
    if not _seq:
        return False
    try:
        from src.domains.runtime.event_store import merge_workspace_identity
        return merge_workspace_identity(_seq, identity)
    except Exception as e:
        log.warning(f"workspace identity merge failed seq={_seq}: {e}")
        return False

def _log_line_rid_fallback(runtime_ids: list[int]) -> int:
    """Issue #6492：log_lines 行内未携带 runtime_id 时的回退归属。

    心跳 runtime_ids 恰为单值 → 该值即行级归属（凭据下唯一在线 runtime，
    无歧义）；多值凭据没有行级归属线索，不猜——落 0，新 worker 行内打标
    上线后自愈。
    """
    return runtime_ids[0] if len(runtime_ids) == 1 else 0


class TaskStartBody(BaseModel):
    workspace_identity: dict | None = None


class ProgressBody(BaseModel):
    summary: str = ""
    step: int = 0
    total: int = 0


class MessagesBody(BaseModel):
    messages: list = []


class RecoverOrphansBody(BaseModel):
    active_task_ids: list[str] = []


class UsageBody(BaseModel):
    provider: str = ""
    model: str = ""
    input: int = 0
    output: int = 0
    cache: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    turn: int = 0
    cost_usd: float | None = None
    cost_status: str = ""
    source: str = ""


class CompleteBody(BaseModel):
    result_text: str = ""
    exit_code: int = 0
    session_id: str = ""
    work_dir: str = ""
    engine: str = ""
    run_token: str = ""
    task_errors: list[Union[str, dict]] = []
    write_denied: bool = False


class FailBody(BaseModel):
    error: str = ""
    failure_reason: str = ""
    exit_code: int = -1
    run_token: str = ""
    error_code: str = ""
    task_errors: list[Union[str, dict]] = []


class RequeueBody(BaseModel):
    force: bool = False
    run_token: str = ""
    queue_wait: str = ""
    session_conflict: bool = False



def _require_credential(request: Request) -> int:
    return _auth_credential(request)


def _credential_max_concurrent(cursor, credential_id) -> int:
    """凭据的 worker 总并发上限用于回显（0/缺列=不限额，Issue #6734）。

    register/heartbeat/whoami 让 worker 端感知服务端下发的上限；未迁移老库缺列时回退
    0（不限额），不阻断主链路。
    """
    try:
        cursor.execute(
            "SELECT COALESCE(max_concurrent, 0) FROM runtime_credentials WHERE id=?",
            (int(credential_id or 0),))
        row = cursor.fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _spec_cores(spec) -> int | None:
    import re as _re
    match = _re.match(r"^\s*(\d+)\s*C", str(spec or ""), _re.IGNORECASE)
    return int(match.group(1)) if match else None


def _spec_max_concurrent_quota(spec) -> int | None:
    cores = _spec_cores(spec)
    if cores is None or cores < 1:
        return None
    return min(20, max(2, cores))


def _runtime_credential_columns(c) -> set:
    from src.kernel.ddl_safety import table_columns_probe
    cols, err = table_columns_probe(c, "runtime_credentials")
    return set() if err else set(cols)


def _device_concurrency_correction(c, credential_id: int,
                                   reported_override: int | None = None) -> int | None:
    try:
        cols = _runtime_credential_columns(c)
        if "spec" not in cols:
            return None
        spec_expr = "COALESCE(spec, '')"
        if "device_name" in cols:
            row = c.execute(
                f"SELECT COALESCE(device_name, ''), {spec_expr} FROM runtime_credentials WHERE id=?",
                (int(credential_id),)).fetchone()
        else:
            row = c.execute(
                f"SELECT '', {spec_expr} FROM runtime_credentials WHERE id=?",
                (int(credential_id),)).fetchone()
        if not row:
            return None
        device_key = str(row[0] or "").strip()
        spec = row[1] or ""
        worker_expr = ("COALESCE(rc.worker_max_concurrent, 0)"
                       if "worker_max_concurrent" in cols else "0")
        if device_key and "device_name" in cols:
            c.execute(
                f"SELECT rc.id, {worker_expr}, COUNT(ar.id), COALESCE(rc.spec, '') "
                "FROM runtime_credentials rc "
                "LEFT JOIN agent_runtimes ar ON ar.credential_id=rc.id "
                "WHERE TRIM(COALESCE(rc.device_name, ''))=? "
                f"GROUP BY rc.id, COALESCE(rc.spec, ''), {worker_expr}",
                (device_key,))
        else:
            c.execute(
                f"SELECT rc.id, {worker_expr}, COUNT(ar.id), COALESCE(rc.spec, '') "
                "FROM runtime_credentials rc "
                "LEFT JOIN agent_runtimes ar ON ar.credential_id=rc.id "
                "WHERE rc.id=? "
                f"GROUP BY rc.id, COALESCE(rc.spec, ''), {worker_expr}",
                (int(credential_id),))
        rows = c.fetchall() or []
    except Exception as e:
        log.debug(f"device concurrency check query failed cred={credential_id}: {e}")
        return None
    engines = 0
    reported_total = 0
    max_reported = 0
    fallback_spec = ""
    for row in rows:
        try:
            row_cid = int(row[0] or 0)
            engines += max(0, int(row[2] or 0))
            if row_cid == int(credential_id) and reported_override is not None:
                reported = max(0, int(reported_override))
            else:
                reported = max(0, int(row[1] or 0))
            reported_total += reported * max(0, int(row[2] or 0))
            max_reported = max(max_reported, reported)
            if not fallback_spec and row[3]:
                fallback_spec = str(row[3])
        except (TypeError, ValueError):
            continue
    quota = _spec_max_concurrent_quota(spec or fallback_spec)
    if quota is None or engines <= 0 or reported_total <= quota:
        return None
    correction = max(2, quota // engines)
    if correction >= max_reported:
        log.warning(f"max_concurrent overprovision cannot be reduced further: "
                    f"cred={credential_id} engines={engines} reported_total={reported_total} "
                    f"quota={quota} floor={correction}")
        return None
    log.warning(
        f"max_concurrent overprovision: cred={credential_id} engines={engines} "
        f"reported_total={reported_total} > quota={quota}, correction={correction}")
    return correction


def _store_worker_concurrency_report(c, credential_id: int,
                                     reported_max_concurrent: int | None,
                                     spec: str = "") -> None:
    try:
        cols = _runtime_credential_columns(c)
        if reported_max_concurrent is not None and "worker_max_concurrent" in cols:
            c.execute(
                "UPDATE runtime_credentials SET worker_max_concurrent=? WHERE id=?",
                (max(0, int(reported_max_concurrent)), int(credential_id)))
        if spec and "spec" in cols:
            c.execute("UPDATE runtime_credentials SET spec=? WHERE id=?",
                      (str(spec), int(credential_id)))
    except Exception as e:
        log.warning(f"worker concurrency report store failed cred={credential_id}: {e}")


def _resolve_probe_fresh_window() -> int:
    _interval = resolve_probe_interval_seconds()
    _default = 2 * _interval
    _raw = (os.environ.get("RUNTIME_PROBE_FRESH_WINDOW") or "").strip()
    if not _raw:
        return _default
    try:
        _window = int(_raw)
    except ValueError:
        log.warning(f"RUNTIME_PROBE_FRESH_WINDOW 非法值 '{_raw}'（非整数），回退默认 {_default}s")
        return _default
    if _window < 1 or _window > 86400:
        log.warning(f"RUNTIME_PROBE_FRESH_WINDOW 非法值 '{_raw}'（超出 1~86400 范围），回退默认 {_default}s")
        return _default
    return _window



def _positive_int(value) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _parse_ri_platform(ri_raw) -> str:
    from src.domains.runtime.public import runtime_info_platform
    return runtime_info_platform(ri_raw)


def _credential_runtime_type(c, credential_id: int) -> tuple[str, str]:
    row = c.execute(
        "SELECT cred_type, platform FROM runtime_credentials WHERE id=?",
        (credential_id,)).fetchone()
    cred_type = (str(row[0] or "").strip().lower() if row else "") or "worker"
    platform = (str(row[1] or "").strip().lower() if row else "")
    if cred_type == "sandbox":
        return "cloud", "credential.cred_type"
    if platform:
        return "cloud", "credential.platform"
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
        if sandbox_provider_ids_by_credential(int(credential_id)):
            return "cloud", "provider_binding"
    except Exception as _pb_e:
        log.warning(f"runtime_register: provider binding lookup failed "
                    f"credential={credential_id}: {_pb_e}")
    return "local", "credential"


def _provider_health_only_failure(rt: dict) -> bool:
    if bool(rt.get("healthy", True)):
        return False
    llm = rt.get("llm_provider")
    if not isinstance(llm, dict) or "ok" not in llm or bool(llm.get("ok")):
        return False
    alignment = rt.get("model_alignment")
    if isinstance(alignment, dict) and str(alignment.get("status") or "").strip().lower() == "misaligned":
        return False
    if "healthy_without_provider" in rt:
        return bool(rt.get("healthy_without_provider"))
    return bool(str(rt.get("version") or "").strip())

def _sanitize_ri_provider_id(ri_val, credential_id: int):
    try:
        obj = (json.loads(ri_val) if isinstance(ri_val, str) and ri_val.strip()
               else (ri_val if isinstance(ri_val, dict) else {}))
    except Exception:
        return ri_val
    if not isinstance(obj, dict):
        return ri_val
    pid = str(obj.get("provider_id") or "").strip()
    if not pid:
        return ri_val
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
        allowed = {str(x) for x in (sandbox_provider_ids_by_credential(int(credential_id)) or [])}
    except Exception as _e:
        log.warning(f"register provider binding lookup failed credential={credential_id}: {_e}")
        allowed = set()
    if pid in allowed:
        return ri_val
    log.warning(f"register rejected runtime_info.provider_id: credential={credential_id} "
                f"provider={pid} reason=provider_not_bound")
    obj.pop("provider_id", None)
    obj.pop("provider_uid", None)
    return json.dumps(obj, ensure_ascii=False)


@router.post("/register", operation_id="runtime_register", summary="Register worker engines", description="Worker credential auth + idempotent agent_runtimes upsert by instance key; returns authoritative runtime ids.")
@audited
def runtime_register(body: RuntimeRegBody, request: Request, credential_id: int = Depends(_require_credential)):
    registered = []
    instance_conflicts: list[dict] = []
    registered_correction = None
    client_ip = _client_ip(request)
    _device_governance = "legacy"
    try:
        from src.domains.contracts import sandbox_control as _mg_bind
        _device_governance = _mg_bind.sandbox_provider_governance_by_credential(credential_id)
    except Exception as _bg_e:
        log.debug(f"register device governance lookup skipped: {_bg_e}")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, device_name, name FROM runtime_credentials "
                  "WHERE id=? AND status='active'", (credential_id,))
        cred_ident = c.fetchone()
        if not cred_ident:
            raise HTTPException(status_code=401, detail={"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "runtime credential revoked or not found"})
        from src.domains.runtime.public import ensure_credential_uid as _ensure_cred_uid
        _cred_uid = _ensure_cred_uid(credential_id, c)
        _tracked: dict = {}
        if _cred_uid:
            try:
                from src.domains.runtime.engine import worker_instances as _winst
                _tracked = _winst.record_registration(
                    c, _cred_uid, cred_ident[2] or "",
                    instance_id=body.instance_id, device_name=body.device_name,
                    host_name=body.host_name, workdir=body.workdir, pid=body.pid)
            except Exception as _wi_e:
                log.warning(f"runtime_register: worker instance tracking skipped "
                            f"credential={credential_id}: {_wi_e}")
        _conflict = (_tracked or {}).get("conflict")
        if _conflict:
            instance_conflicts.append(_conflict)
            log.warning("worker_identity_conflict: " + json.dumps(
                _conflict, ensure_ascii=False))
        _existing_dev = (cred_ident[1] or "").strip()
        _new_dev = (body.device_name or "").strip()
        if (_device_governance == "review" and _existing_dev and _new_dev
                and _existing_dev != _new_dev):
            raise HTTPException(status_code=409, detail={
                "code": 409, "error_code": "DEVICE_MISMATCH",
                "message": "this credential is already bound to another device",
                "bound_device": _existing_dev})
        _now_iso = datetime.now(timezone.utc).isoformat()
        if _existing_dev and _new_dev and _existing_dev != _new_dev and _conflict:
            log.warning("worker_device_name_conflict: " + json.dumps({
                "event": "worker_device_name_conflict", "credential_uid": _cred_uid,
                "credential_name": cred_ident[2] or "",
                "kept_device_name": _existing_dev, "rejected_device_name": _new_dev,
                "workdir": body.workdir,
                "active_instances": (_conflict or {}).get("active_instances", []),
            }, ensure_ascii=False))
            _dev_to_write = _existing_dev
        else:
            _dev_to_write = _new_dev or _existing_dev
        c.execute("UPDATE runtime_credentials SET device_name=?, last_seen_at=?, last_ip=?, "
                  "credential_rejected_at='', credential_reject_reason='' WHERE id=?",
                  (_dev_to_write, _now_iso, client_ip, credential_id))
        c.execute("SELECT scope, owner_name, owner_id, repo_key, org_id FROM runtime_credentials WHERE id=?", (credential_id,))
        cred_row = c.fetchone()
        cred_scope = (cred_row[0] if cred_row and cred_row[0] else "global").strip().lower()
        owner_id = (cred_row[2] or "") if cred_row else ""
        cred_repo_key = (cred_row[3] or "") if cred_row else ""
        from src.kernel.org_scope import normalize_org_id as _org_key
        _raw_org = cred_row[4] if cred_row else None
        cred_org_id = _org_key(_raw_org)
        if cred_scope == "user" and cred_row and cred_row[1]:
            try:
                from src.domains.mgmt import public as _mgmt_public_acc
                _aid = _mgmt_public_acc.account_id_by_username_first_any(cred_row[1], cursor=c)
                if _aid:
                    owner_id = _aid
            except Exception as _acc_e:
                log.debug(f"register owner_id align by username skipped ({cred_row[1]}): {_acc_e}")
        from src.domains.runtime.public import ensure_credential_uid, rebase_engine_uid_references
        from src.kernel.engine_uid import derive_engine_uid, cloud_anchor_from_runtime_info
        _auth_runtime_type, _auth_runtime_source = _credential_runtime_type(c, credential_id)
        if not _cred_uid:
            _cred_uid = ensure_credential_uid(credential_id, c)
        skills_by_name = {}
        for ls in body.local_skills or []:
            eng = (ls.get("engine") or "").strip().lower()
            if eng:
                skills_by_name[eng] = json.dumps(ls.get("skills") or [], ensure_ascii=False)
        from src.domains.runtime.engine.engine_select import merge_duplicate_engine_rows
        _rid_map = merge_duplicate_engine_rows(credential_id, c)
        for rt in body.runtimes or []:
            _raw_name = (rt.get("name") or "").strip().lower()
            if not _raw_name:
                continue
            from src.domains.runtime.engine.instances import normalize_engine_name, engine_display_name
            name = normalize_engine_name(_raw_name)
            _display_fallback = engine_display_name(_raw_name)
            _inst_raw = rt.get("installed")
            if _inst_raw is not None and str(_inst_raw).strip().lower() in ("false", "0"):
                _cap0 = rt.get("backend_capability") if isinstance(rt.get("backend_capability"), dict) else {}
                _cap0_status = str(_cap0.get("status") or "unavailable").strip().lower()
                _cap0_reason = str(_cap0.get("reason") or "backend CLI not found / engine not installed")
                _cap0_checked = str(_cap0.get("checked_at") or datetime.now(timezone.utc).isoformat())
                _row0 = c.execute(
                    "SELECT id, last_seen_at FROM agent_runtimes "
                    "WHERE credential_id=? AND lower(name) IN (?,?) "
                    "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                    (credential_id, name, _raw_name, name)).fetchone()
                if _row0:
                    _rid0 = _row0[0]
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_reg
                        _bh_reg.observe_capability(c, _rid0, _cap0_status,
                                                   _cap0_reason, _cap0_checked)
                    except Exception as _bhe:
                        log.warning(f"register: capability observe failed for runtime={_rid0}: {_bhe}")
                    c.execute("UPDATE agent_runtimes SET installed=0, healthy=0, "
                              "backend_status=?, backend_reason=?, backend_checked_at=? "
                              "WHERE id=?", (_cap0_status, _cap0_reason, _cap0_checked, _rid0))
                    from src.domains.runtime.engine.health import apply_runtime_state as _ars_reg
                    _ars_reg(c, _rid0, "offline", _row0[1] or "")
                else:
                    log.debug(
                        f"register: engine {name} not installed/unavailable "
                        f"(credential={credential_id}); no runtime row to mark")
                continue
            _ls_json = skills_by_name.get(name, "[]")

            _ri_sanitized = _sanitize_ri_provider_id(
                rt.get("runtime_info") or "{}", credential_id)
            _anchor = cloud_anchor_from_runtime_info(
                {**rt, "runtime_info": _ri_sanitized})
            _engine_uid = derive_engine_uid(_cred_uid, name, cred_scope, owner_id, "",
                                             engine_type=_anchor[0],
                                             provider_id=_anchor[1],
                                             template_id=_anchor[2],
                                             provider_uid=_anchor[3],
                                             template_uid=_anchor[4])

            c.execute("SELECT id, scope, owner_id, repo_key, org_id, desired_plugins FROM agent_runtimes "
                      "WHERE credential_id=? AND lower(name) IN (?,?) "
                      "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                      (credential_id, name, _raw_name, name))
            row = c.fetchone()
            _row_uid = ""
            if row:
                try:
                    _ou = c.execute("SELECT engine_uid FROM agent_runtimes WHERE id=?",
                                    (row[0],)).fetchone()
                    _row_uid = (_ou[0] or "") if _ou else ""
                except Exception:
                    _row_uid = ""

            _role_tags_json = ""
            try:
                _rt = rt.get("role_tags") or []
                if isinstance(_rt, list) and _rt:
                    _role_tags_json = json.dumps([str(t).strip().lower() for t in _rt if str(t).strip()], ensure_ascii=False)
            except Exception:
                _role_tags_json = ""
            _model_name = str(rt.get("model") or "").strip()[:120]
            _ri_val = _ri_sanitized
            _ri_platform = (rt.get("provider") or "").strip() or _parse_ri_platform(_ri_val)
            _payload_rt_raw = str(rt.get("runtime_type") or "").strip().lower()
            if _payload_rt_raw:
                from src.domains.runtime.engine.provider_check import normalize_runtime_type
                if normalize_runtime_type(_payload_rt_raw) != _auth_runtime_type:
                    log.warning(f"runtime_register: runtime_type mismatch engine={name} "
                                f"credential={credential_id} payload={_payload_rt_raw} "
                                f"server={_auth_runtime_type} source={_auth_runtime_source}; "
                                f"using server value")
            _ri_type = _auth_runtime_type
            _reported_healthy = bool(rt.get("healthy", True))
            if _auth_runtime_type == "cloud" and _provider_health_only_failure(rt):
                _reported_healthy = True
            _prior_cloud = False
            if row:
                rid = row[0]
                _row_desired_json = row[5] or "[]"

                try:
                    apply_runtime_state(c, rid, "online", datetime.now(timezone.utc).isoformat())
                    _model_name = str(rt.get("model") or "").strip()[:120]
                    c.execute("UPDATE agent_runtimes SET name=?, version=?, healthy=?, installed=1, cli_path=?, local_skills=?, worker_version=?, engine_uid=?, credential_uid=?, runtime_info=?, provider=?, runtime_type=?, detached_from_scenes_at=''"
                              + (", role_tags=?" if _role_tags_json else "")
                              + (", model_name=?, model_source='worker_report', model_reported_at=?" if _model_name else "")
                              + " WHERE id=?",
                              (name, rt.get("version", ""), _register_healthy_guard(c, rid, _reported_healthy),
                               rt.get("cli_path", ""), _ls_json, body.cli_version,
                               _engine_uid, _cred_uid,
                               _ri_val if isinstance(_ri_val, str) and _ri_val.strip() else "{}",
                               _ri_platform, _ri_type)
                              + ((_role_tags_json,) if _role_tags_json else ())
                              + (( _model_name, datetime.now(timezone.utc).isoformat()) if _model_name else ())
                              + (rid,))
                except Exception:
                    apply_runtime_state(c, rid, "online", datetime.now(timezone.utc).isoformat())
                    _model_name = str(rt.get("model") or "").strip()[:120]
                    c.execute("UPDATE agent_runtimes SET name=?, version=?, healthy=?, installed=1, cli_path=?, local_skills=?, worker_version=?, detached_from_scenes_at=''"
                              + (", role_tags=?" if _role_tags_json else "")
                              + (", model_name=?, model_source='worker_report', model_reported_at=?" if _model_name else "")
                              + " WHERE id=?",
                              (name, rt.get("version", ""), _register_healthy_guard(c, rid, _reported_healthy),
                               rt.get("cli_path", ""), _ls_json, body.cli_version)
                              + ((_role_tags_json,) if _role_tags_json else ())
                              + (( _model_name, datetime.now(timezone.utc).isoformat()) if _model_name else ())
                              + (rid,))
                else:
                    if _row_uid and _row_uid != _engine_uid:
                        _rb = rebase_engine_uid_references(c, _row_uid, _engine_uid)
                        log.info("engine_change_event: " + json.dumps(
                            {"event": "engine_uid_anchor_rebased", "runtime_id": rid,
                             "engine": name, "old_engine_uid": _row_uid,
                             "new_engine_uid": _engine_uid, "report": _rb},
                            ensure_ascii=False))

                if ((row[1] or "") != cred_scope or (row[2] or "") != owner_id
                        or (row[3] or "") != (cred_repo_key or "")
                        or _org_key(row[4]) != _org_key(cred_org_id)):
                    c.execute("UPDATE agent_runtimes SET scope=?, owner_id=?, repo_key=?, org_id=? WHERE id=?",
                              (cred_scope, owner_id, cred_repo_key, str(cred_org_id), rid))
                    _ev = {"event": "engine_scope_synced", "credential_id": credential_id,
                           "runtime_id": rid, "engine": name,
                           "old": {"scope": row[1] or "", "owner_id": row[2] or "",
                                   "repo_key": row[3] or "", "org_id": _org_key(row[4])},
                           "new": {"scope": cred_scope, "owner_id": owner_id,
                                   "repo_key": cred_repo_key, "org_id": cred_org_id}}
                    log.info("engine_change_event: " + json.dumps(_ev, ensure_ascii=False))

            else:
                try:
                    c.execute(

                        "INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`, version, healthy, installed, status, last_seen_at, cli_path, scope, owner_id, local_skills, repo_key, worker_version, org_id, role_tags, engine_uid, credential_uid, runtime_info, provider, runtime_type, model_name, model_source, model_reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (credential_id, name, rt.get("display_name") or _display_fallback, name, rt.get("version", ""),
                         _reported_healthy, 1, "online",
                         datetime.now(timezone.utc).isoformat(), rt.get("cli_path", ""), cred_scope, owner_id, _ls_json, cred_repo_key, body.cli_version, cred_org_id, _role_tags_json, _engine_uid, _cred_uid,
                         _ri_val if isinstance(_ri_val, str) and _ri_val.strip() else "{}",
                         _ri_platform, _ri_type,
                         _model_name, "worker_report" if _model_name else "",
                         datetime.now(timezone.utc).isoformat() if _model_name else ""))
                except Exception:
                    c.execute(
                        "INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`, version, healthy, installed, status, last_seen_at, cli_path, scope, owner_id, local_skills, repo_key, worker_version, org_id, role_tags, model_name, model_source, model_reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (credential_id, name, rt.get("display_name") or _display_fallback, name, rt.get("version", ""),
                         _reported_healthy, 1, "online",
                         datetime.now(timezone.utc).isoformat(), rt.get("cli_path", ""), cred_scope, owner_id, _ls_json, cred_repo_key, body.cli_version, cred_org_id, _role_tags_json,
                         _model_name, "worker_report" if _model_name else "",
                         datetime.now(timezone.utc).isoformat() if _model_name else ""))
                rid = c.lastrowid
                _row_desired_json = "[]"
            if not rt.get("display_name"):
                try:
                    c.execute(
                        "UPDATE agent_runtimes SET display_name=? WHERE id=? "
                        "AND (display_name IS NULL OR display_name='' "
                        "OR lower(display_name)=?)",
                        (_display_fallback, rid, name))
                except Exception as _dn_e:
                    log.debug(f"register: display_name repair failed for {name}: {_dn_e}")
            try:
                from src.domains.runtime.engine.sandbox_capacity import (
                    apply_cloud_max_concurrent as _apply_mc)
                _apply_mc(c, rid, _ri_type, _ri_val)
            except Exception as _mc_e:
                log.warning(f"register: derive max_concurrent failed for {name}: {_mc_e}")
            try:
                _cap = rt.get("backend_capability")
                if isinstance(_cap, dict) and _cap.get("status"):
                    from src.domains.runtime.engine import backend_health as _bh_reg2
                    _bh_reg2.observe_capability(
                        c, rid, str(_cap.get("status")), str(_cap.get("reason") or ""),
                        str(_cap.get("checked_at") or ""))
            except Exception as _cap_e:
                log.warning(f"register: backend capability apply failed for {name}: {_cap_e}")
            try:
                from src.domains.runtime.engine import provider_check as _pc_reg
                _pc_reg.apply_registration_state(
                    c, rid, name,
                    rt.get("llm_provider") if isinstance(rt.get("llm_provider"), dict) else None,
                    runtime_type=_auth_runtime_type)
            except Exception as _pc_e:
                log.warning(f"register: llm provider check failed for {name}: {_pc_e}")
            try:
                from src.domains.runtime.engine import model_alignment as _ma_reg
                _ma_reg.apply_registration_state(
                    c, rid, name,
                    rt.get("model_alignment") if isinstance(rt.get("model_alignment"), dict) else None)
            except Exception as _ma_e:
                log.warning(f"register: model alignment apply failed for {name}: {_ma_e}")
            try:
                c.execute(
                    "UPDATE agent_runtimes SET engine_type=?, provider_id=?, template_id=?, "
                    "provider_uid=?, template_uid=? WHERE id=?",
                    (_anchor[0] or "", _anchor[1] or "", _anchor[2] or "",
                     _anchor[3] or "", _anchor[4] or "", rid))
            except Exception:
                pass
            _ev = rt.get("env_visibility") if isinstance(rt, dict) else None
            if isinstance(_ev, dict):
                try:
                    _ev_json = json.dumps(_shrink_env_visibility(_ev), ensure_ascii=False)
                    _ev_verdict = str(_ev.get("verdict") or "").strip().lower()
                    if _ev_verdict not in ("ok", "fail"):
                        _ev_verdict = "unknown"
                    _ev_at = ""
                    try:
                        _at_raw = _ev.get("at")
                        _at_num = float(_at_raw)
                        _ev_at = datetime.fromtimestamp(_at_num, timezone.utc).isoformat()
                    except (TypeError, ValueError, OSError, OverflowError):
                        _ev_at = datetime.now(timezone.utc).isoformat()
                    c.execute(
                        "UPDATE agent_runtimes SET env_visibility=?, env_probe_verdict=?, "
                        "env_probed_at=? WHERE id=?",
                        (_ev_json, _ev_verdict, _ev_at, rid))
                except Exception as _ev_e:
                    log.warning(f"runtime_register: env_visibility store failed rid={rid}: {_ev_e}")
            c.execute("SELECT ifnull(tags_user_set,0), ifnull(role_tags,'') FROM agent_runtimes WHERE id=?", (rid,))
            _ts_row = c.fetchone()
            _user_set = (_ts_row[0] if _ts_row else 0) or 0
            _declared_src = _role_tags_json or ((_ts_row[1] if _ts_row else "") or "")
            _declared: list = []
            try:
                _parsed = json.loads(_declared_src) if _declared_src else []
                if isinstance(_parsed, list):
                    _declared = [str(t).strip().lower() for t in _parsed if str(t).strip()]
            except Exception:
                _declared = []
            _seeded = seed_role_caps_from_declared(c, rid, _declared, _user_set)
            if not _seeded:
                try:
                    from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc
                    _ensure_rc(c, rid, declared=_declared, user_set=_user_set, source="register")
                except Exception as _erc:
                    log.warning(f"runtime_register: role caps ensure failed rid={rid}: {_erc}")
            try:
                c.execute(
                    "UPDATE engine_capabilities SET engine_uid=? WHERE runtime_id=? AND (engine_uid IS NULL OR engine_uid='')",
                    (_engine_uid, rid))
            except Exception:
                pass
            from src.domains.mgmt.routes.settings import _sync_agent_tags
            _sync_agent_tags(rid, c)
            try:
                from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags as _sdat
                _st_row = c.execute("SELECT scene_tags FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
                _et = ""
                try:
                    _et = (json.loads(rt.get("runtime_info") or "{}").get("engine_type") or "")
                except Exception:
                    _et = ""
                _sdat(c, rid, name, cred_scope, _st_row[0] if _st_row else "", engine_uid=_engine_uid,
                      engine_type=_et)
            except Exception as _at_e:
                log.warning(f"runtime_register: agent_tags derive failed for {rid}: {_at_e}")
            _desired_plugins: list[str] = []
            try:
                from src.domains.mgmt.plugins.resolver import desired_plugins_for_tags as _dpft
                _tags = []
                if isinstance(rt.get("role_tags"), list):
                    _tags = [str(t).strip().lower() for t in rt["role_tags"] if str(t).strip()]
                if not _tags:
                    _ec = c.execute(
                        "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,)).fetchall()
                    _tags = [r[0] for r in _ec if r and r[0]]
                _desired_plugins = _dpft(_tags)
            except Exception as _dp_err:
                log.warning(f"runtime_register: desired_plugins resolve failed: {_dp_err}")
            try:
                _console_desired = json.loads(_row_desired_json) if _row_desired_json else []
                if isinstance(_console_desired, list):
                    _desired_plugins = sorted(set(_desired_plugins) | {
                        str(n).strip() for n in _console_desired if str(n).strip()})
            except Exception:
                pass
            registered.append({"id": rid, "name": name,
                               "desired_plugins": _desired_plugins, "engine_uid": _engine_uid})
        if body.max_concurrent is not None or body.spec:
            _store_worker_concurrency_report(c, credential_id, body.max_concurrent, body.spec)
        if body.max_concurrent is not None:
            registered_correction = _device_concurrency_correction(
                c, credential_id, int(body.max_concurrent))
        _cred_max = _credential_max_concurrent(c, credential_id)
        db.commit()
    probe_url = ""
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        if _storage is not None:
            with db_lock:
                _c = db.cursor()
                _row = _c.execute(
                    "SELECT file_path FROM skill WHERE file_path != '' AND is_active=1 LIMIT 1").fetchone()
            if (_row and _row[0]):
                probe_url = _storage.temporary_url(_row[0], expires=int(os.environ.get("RUNTIME_PROBE_URL_TTL", "300")))
    except Exception:
        pass
    _resp = {"runtimes": registered, "server_url": _server_url(), "probe_url": probe_url,
             "max_concurrent": _cred_max}
    if instance_conflicts:
        _resp["instance_conflicts"] = instance_conflicts
    if registered_correction is not None:
        _resp["corrected_max_concurrent"] = registered_correction
    return _resp


@router.post("/heartbeat")
async def runtime_heartbeat(body: HeartbeatBody, request: Request, credential_id: int = Depends(_require_credential)):
    return await asyncio.to_thread(_heartbeat_impl, body, request, credential_id)


def _heartbeat_impl(body: HeartbeatBody, request: Request, credential_id: int):
    now = datetime.now(timezone.utc).isoformat()
    client_ip = _client_ip(request)
    cancelled_tasks = []
    _corrected = None
    with _runtime_cursor() as c:
        _set = ["last_seen_at=?", "last_ip=?"]
        _vals: list = [now, client_ip]
        _disk_reported = False
        for _col, _val in (("cpu_percent", body.cpu_percent),
                           ("memory_percent", body.memory_percent),
                           ("disk_percent", body.disk_percent),
                           ("disk_avail_bytes", body.disk_avail_bytes),
                           ("disk_total_bytes", body.disk_total_bytes),
                           ("disk_inode_avail", body.disk_inode_avail),
                           ("disk_inode_total", body.disk_inode_total),
                           ("tmp_percent", body.tmp_percent),
                           ("bandwidth_percent", body.bandwidth_percent),
                           ("bandwidth_mbps", body.bandwidth_mbps),
                           ("load_avg", body.load_avg)):
            if _val is not None:
                _set.append(f"{_col}=?")
                _vals.append(_val)
                if _col.startswith("disk_"):
                    _disk_reported = True
        if _disk_reported:
            _set.append("disk_reported_at=?")
            _vals.append(now)
        if body.mem_available_mb is not None:
            _set.append("mem_available_mb=?")
            _vals.append(body.mem_available_mb)
            _set.append("mem_reported_at=?")
            _vals.append(now)
        if body.spec:
            _set.append("spec=?")
            _vals.append(body.spec)
        if body.max_concurrent is not None:
            _mc_cols = _runtime_credential_columns(c)
            if "worker_max_concurrent" in _mc_cols:
                _set.append("worker_max_concurrent=?")
                _vals.append(max(0, int(body.max_concurrent)))
        for _acp_col, _acp_val in (("acp_state_db_bytes", body.acp_state_db_bytes),
                                   ("acp_state_db_cleanup_counts", body.acp_state_db_cleanup_counts),
                                   ("acp_state_db_bytes_freed_total", body.acp_state_db_bytes_freed_total),
                                   ("acp_resume_skipped_total", body.acp_resume_skipped_total)):
            _set.append(f"{_acp_col}=?")
            _vals.append(_acp_val)
        for _jan_col, _jan_val in (("tmp_janitor_removed_items_total",
                                    body.tmp_janitor_removed_items_total),
                                   ("tmp_janitor_removed_bytes_total",
                                    body.tmp_janitor_removed_bytes_total),
                                   ("session_tmpdir_space_fallback_total",
                                    body.session_tmpdir_space_fallback_total),
                                   ("session_tmpdir_high_usage_total",
                                    body.session_tmpdir_high_usage_total),
                                   ("session_tmpdir_unavailable_total",
                                    body.session_tmpdir_unavailable_total)):
            if _jan_val is not None:
                _set.append(f"{_jan_col}=?")
                _vals.append(_jan_val)
        for _ca_col, _ca_val in (("codearts_tasks_residual_dirs",
                                  body.codearts_tasks_residual_dirs),
                                 ("codearts_tasks_residual_bytes",
                                  body.codearts_tasks_residual_bytes)):
            if _ca_val is not None:
                _set.append(f"{_ca_col}=?")
                _vals.append(_ca_val)
        for _oc_col, _oc_val in (("opencode_state_db_bytes", body.opencode_state_db_bytes),
                                 ("opencode_state_db_wal_bytes", body.opencode_state_db_wal_bytes),
                                 ("opencode_state_db_total_bytes", body.opencode_state_db_total_bytes),
                                 ("opencode_state_db_growth_bytes", body.opencode_state_db_growth_bytes),
                                 ("opencode_state_db_cleanup_counts", body.opencode_state_db_cleanup_counts),
                                 ("opencode_state_db_bytes_freed_total", body.opencode_state_db_bytes_freed_total),
                                 ("opencode_state_db_cleanup_failed_total", body.opencode_state_db_cleanup_failed_total),
                                 ("probe_failure_reason_counts", body.probe_failure_reason_counts)):
            if _oc_val is not None:
                _set.append(f"{_oc_col}=?")
                _vals.append(_oc_val)
        for _po_col, _po_val in (("proc_orphan_removed_total",
                                  body.proc_orphan_removed_total),
                                 ("proc_orphan_kept_total",
                                  body.proc_orphan_kept_total),
                                 ("proc_orphan_escalated_total",
                                  body.proc_orphan_escalated_total),
                                 ("proc_orphan_failed_total",
                                  body.proc_orphan_failed_total)):
            if _po_val is not None:
                _set.append(f"{_po_col}=?")
                _vals.append(_po_val)
        for _vc_col, _vc_val in (("vcs_legacy_auth_failures_401",
                                  body.vcs_legacy_auth_failures_401),
                                 ("vcs_legacy_auth_failures_403",
                                  body.vcs_legacy_auth_failures_403)):
            if _vc_val is not None:
                _set.append(f"{_vc_col}=?")
                _vals.append(_vc_val)
        c.execute(f"UPDATE runtime_credentials SET {', '.join(_set)} WHERE id=?",
                  _vals + [credential_id])
        try:
            _pp_rows = []
            for _pp_key in POLICY_METRIC_KEYS:
                _pp_val = getattr(body, _pp_key, None)
                if _pp_val is None:
                    continue
                _pp_rows.append((credential_id, _pp_key, int(_pp_val), now))
            if _pp_rows:
                c.executemany(
                    "INSERT INTO grape_t_node_metrics"
                    " (credential_id, metric_key, metric_value, updated_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(credential_id, metric_key) DO UPDATE SET"
                    " metric_value=excluded.metric_value, updated_at=excluded.updated_at",
                    _pp_rows,
                )
        except Exception as _ppm_err:
            global _POLICY_NODE_METRICS_DEGRADED_WARNED
            if not _POLICY_NODE_METRICS_DEGRADED_WARNED:
                _POLICY_NODE_METRICS_DEGRADED_WARNED = True
                log.warning(
                    "runtime_heartbeat: policy node metrics degraded "
                    "(write skipped, heartbeat continues) credential=%s: %s",
                    credential_id, _ppm_err)
            else:
                log.debug(
                    "runtime_heartbeat: policy node metrics still degraded "
                    "credential=%s: %s", credential_id, _ppm_err)
        if body.instance_id or body.workdir or body.host_name:
            try:
                from src.domains.runtime.public import ensure_credential_uid as _ensure_hb_uid
                from src.domains.runtime.engine import worker_instances as _winst_hb
                _hb_cred_uid = _ensure_hb_uid(credential_id, c)
                if _hb_cred_uid:
                    _winst_hb.renew_instance(
                        c, _hb_cred_uid, instance_id=body.instance_id,
                        device_name=body.device_name, host_name=body.host_name,
                        workdir=body.workdir, pid=body.pid)
            except Exception as _wi_hb_e:
                log.warning(f"runtime_heartbeat: worker instance lease renew skipped "
                            f"credential={credential_id}: {_wi_hb_e}")
        if body.runtime_ids:
            ph = ",".join("?" for _ in body.runtime_ids)
            _hb_status = "upgrading" if body.upgrading else "online"
            c.execute(f"UPDATE agent_runtimes SET status=?, last_seen_at=?, "
                      f"detached_from_scenes_at='' WHERE id IN ({ph}) AND credential_id=? "
                      f"AND COALESCE(installed,1)!=0",
                      [_hb_status, now] + body.runtime_ids + [credential_id])
            # worker 上报的引擎探测结果写入 DB（probe_* 列已由 db_setup.py 自动迁移添加）
            # Issue #490：按 last_probe 幂等去重——同一观测（相同 last_probe）重放只刷新状态，
            # 失败重放不递增 probe_fail_count，避免心跳重放导致计数虚增与 Runtime 误摘除。
            # Issue #6556：ok 重放与主观测 ok 同口径清零 probe_fail_count/probe_spawn_fail_count
            # 并把 healthy 置回 1（幂等仅约束“重放当新观测”的累加语义）；healthy 是「当前可用性状态位」，
            # 按本次观测真实结果落值（见重放分支），否则长任务期间 last_probe 不变 → 每次 ok
            # 上报都被去重吃掉 → healthy 停在 0 且无自愈路径（健康分恒 0 + 误报 heartbeat_lost）。
            if body.probe_results:
                for _pname, _pdata in body.probe_results.items():
                    _pstatus = (_pdata.get("status") or "pending") if isinstance(_pdata, dict) else "pending"
                    _platency = (_pdata.get("latency") or 0) if isinstance(_pdata, dict) else 0
                    _plast = (_pdata.get("last_probe") or now) if isinstance(_pdata, dict) else now
                    _perror = (_pdata.get("error") or "") if isinstance(_pdata, dict) else ""
                    _preason = ((str(_pdata.get("reason") or "")
                                if isinstance(_pdata, dict) else ""))[:32]
                    from src.domains.runtime.engine.health import (
                        PROBE_CONCURRENT_STATUS as _CONCURRENT_STATUS,
                        is_concurrent_occupied as _is_concurrent)
                    _concurrent = _is_concurrent(_pstatus, _preason, _perror)
                    if _concurrent:
                        _pstatus = _CONCURRENT_STATUS
                    from src.domains.runtime.engine.instances import normalize_engine_name
                    _pname_raw = str(_pname or "").strip().lower()
                    _pname_norm = normalize_engine_name(_pname_raw)
                    _prid_row = c.execute(
                        "SELECT id FROM agent_runtimes WHERE lower(name) IN (?,?) AND credential_id=? "
                        "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                        (_pname_norm, _pname_raw, credential_id, _pname_norm)).fetchone()
                    _prid = _prid_row[0] if _prid_row else 0
                    _existing_last = c.execute(
                        "SELECT probe_last FROM agent_runtimes WHERE id=?",
                        (_prid,)).fetchone()
                    _existing_last = (_existing_last[0] if _existing_last else "") or ""
                    if _plast and _plast == _existing_last:
                        # 相同观测重放：probe_* 字段值相同（幂等），不把重放当新观测累加连败；
                        # 失败重放不升级健康位（重放单次 fail 不足以摘引擎，#3928）。
                        # Issue #6556：ok 重放与主观测 ok 同口径清零失败计数——否则自愈后计数
                        # 停在阈值前一位，下一条新 fail 即置 healthy=0，「连续 2 次」在自愈
                        # 路径退化为 1 次。probe_ok_streak 只由新观测 ok 分支的 note_probe_ok
                        # 推进：重放不是新探活，不能按心跳频率累计恢复次数，场景加回的推进
                        # 路径仍是新观测。
                        if _pstatus == "ok":
                            c.execute(
                                "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, "
                                "probe_last=?, probe_error=?, probe_reason=?, "
                                "probe_fail_count=0, probe_spawn_fail_count=0, "
                                "healthy=CASE WHEN COALESCE(installed,1)=0 THEN healthy ELSE 1 END "
                                "WHERE id=?",
                                (_pstatus, _platency, _plast, _perror, _preason, _prid)
                            )
                        else:
                            c.execute(
                                "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, "
                                "probe_last=?, probe_error=?, probe_reason=? "
                                "WHERE id=?",
                                (_pstatus, _platency, _plast, _perror, _preason, _prid)
                            )
                        continue
                    if _prid and not _concurrent:
                        try:
                            _cap_status = str(_pdata.get("backend_status") or "").strip().lower()
                            _cap_reason = str(_pdata.get("backend_reason") or _perror or "")
                            if not _cap_status:
                                from src.domains.runtime.engine.backend_capability import (
                                    status_from_probe as _status_from_probe)
                                _cap_status = _status_from_probe(_pname, _pstatus, _perror)
                            if _cap_status:
                                from src.domains.runtime.engine import backend_health as _bh_hb
                                _bh_hb.observe_capability(c, _prid, _cap_status, _cap_reason, _plast)
                        except Exception as _cap_e:
                            log.warning(f"runtime heartbeat capability observe failed "
                                        f"(runtime={_prid}): {_cap_e}")
                    if _concurrent:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, "
                            "probe_last=?, probe_error=?, probe_reason=? WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid))
                        log.info(f"runtime probe concurrent_occupied (not counted as failure): "
                                 f"engine={_pname} credential={credential_id}")
                        continue
                    if _pstatus == "ok":
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=?, "
                            "probe_fail_count=0, probe_spawn_fail_count=0, "
                            "healthy=CASE WHEN COALESCE(installed,1)=0 THEN healthy ELSE 1 END "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason,
                             _prid)
                        )
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_ok(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe ok recovery hook failed (runtime={_prid}): {_rce}")
                    elif _pstatus in ("fail", "model_unreachable"):
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=?, "
                            "probe_fail_count=probe_fail_count+1, probe_spawn_fail_count=0, "
                            "healthy=CASE WHEN probe_fail_count+1>=2 THEN 0 ELSE healthy END "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid)
                        )
                        if _pstatus == "model_unreachable":
                            log.warning(f"runtime probe model_unreachable: engine={_pname} "
                                        f"credential={credential_id} error={_perror[:200]}")
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_break(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe break hook failed (runtime={_prid}): {_rce}")
                    elif _pstatus == "spawn_failed":
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=?, "
                            "probe_spawn_fail_count=probe_spawn_fail_count+1, "
                            "healthy=CASE WHEN probe_spawn_fail_count+1>=? THEN 0 ELSE healthy END "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason,
                             _PROBE_SPAWN_FAIL_TRIP, _prid)
                        )
                        _sf = c.execute(
                            "SELECT probe_spawn_fail_count FROM agent_runtimes WHERE id=?",
                            (_prid,)).fetchone()
                        _sf_count = (_sf[0] or 0) if _sf else 0
                        if _sf_count >= _PROBE_SPAWN_FAIL_TRIP:
                            _sf_hint = (
                                f" | spawn_failed x{_sf_count}: persistent resource exhaustion "
                                "(EMFILE/ENOMEM/EAGAIN); fix: raise fd limit (LimitNOFILE=524288 / ulimit -n), "
                                "free memory, restart worker; engine re-enabled automatically on next ok probe")
                            c.execute(
                                "UPDATE agent_runtimes SET probe_error=?, healthy=0 "
                                "WHERE id=?",
                                (_perror + _sf_hint, _prid)
                            )
                        log.warning(f"runtime probe spawn_failed (not counted as consecutive failure, "
                                    f"spawn_fail_count={_sf_count}/{_PROBE_SPAWN_FAIL_TRIP}): "
                                    f"engine={_pname} credential={credential_id} error={_perror[:200]}")
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_spawn_failed(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime spawn_failed window hook failed (runtime={_prid}): {_rce}")
                    else:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=? "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid)
                        )
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_break(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe break hook failed (runtime={_prid}): {_rce}")
            ph2 = ",".join("?" for _ in body.runtime_ids)
            rows = c.execute(
                f"SELECT id FROM agent_tasks WHERE runtime_id IN ({ph2}) AND status='cancelled'",
                body.runtime_ids
            ).fetchall()
            cancelled_tasks = [r[0] for r in rows]

            try:
                if body.busy_slots is not None:
                    _reported_busy = max(0, int(body.busy_slots))
                    for _rid in body.runtime_ids:
                        c.execute(
                            "UPDATE agent_runtimes SET busy_slots=? "
                            "WHERE id=? AND credential_id=?",
                            (_reported_busy, _rid, credential_id))
                else:
                    for _rid in body.runtime_ids:
                        c.execute(
                            "SELECT COUNT(*) FROM agent_tasks "
                            "WHERE runtime_id=? AND status IN ('dispatched','running')",
                            (_rid,))
                        _actual = c.fetchone()[0] or 0
                        c.execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (_rid,))
                        _busy = c.fetchone()[0] or 0
                        if _busy != _actual:
                            log.info(f"heartbeat busy_slots reconcile: runtime={_rid} "
                                     f"busy={_busy} actual={_actual} -> reset")
                            c.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?",
                                      (_actual, _rid))
            except Exception as _bre:
                log.warning(f"heartbeat busy_slots reconcile failed: {_bre}")
            try:
                from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags as _sdat_hb
                for _rid in body.runtime_ids:
                    _hb_row = c.execute(
                        "SELECT r.name, r.scene_tags, r.engine_uid, COALESCE(rc.scope,'global'), r.runtime_info, "
                        "ifnull(r.role_tags,''), ifnull(r.tags_user_set,0) "
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.id=? AND r.credential_id=?", (_rid, credential_id)).fetchone()
                    if _hb_row:
                        _et_hb = ""
                        try:
                            _et_hb = (json.loads(_hb_row[4] or "{}").get("engine_type") or "")
                        except Exception:
                            _et_hb = ""
                        _user_set_hb = _hb_row[6] or 0
                        try:
                            _p_decl = json.loads(_hb_row[5] or "[]")
                            if not isinstance(_p_decl, list):
                                _p_decl = []
                        except Exception:
                            _p_decl = []
                        try:
                            _seeded = (seed_role_caps_from_declared(c, _rid, _p_decl, _user_set_hb)
                                       if _p_decl else [])
                            if not _seeded:
                                from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc_hb
                                _ensure_rc_hb(c, _rid, declared=_p_decl, user_set=_user_set_hb,
                                              source="heartbeat")
                        except Exception as _sde:
                            log.warning(f"heartbeat role caps ensure failed (runtime={_rid}): {_sde}")
                        _sdat_hb(c, _rid, _hb_row[0], _hb_row[3], _hb_row[1], engine_uid=_hb_row[2] or "",
                                 engine_type=_et_hb)
            except Exception as _at_e:
                log.warning(f"heartbeat agent_tags derive failed: {_at_e}")
        if body.max_concurrent is not None:
            _corrected = _device_concurrency_correction(
                c, credential_id, int(body.max_concurrent))
        _cred_max = _credential_max_concurrent(c, credential_id)
        try:
            c.connection.commit()
        except Exception:
            db.commit()

    _log_ingest: dict | None = None
    if body.log_lines:
        import os as _os, json as _json
        from src.kernel.config import LOG_DIR
        _worker_log_dir = _os.path.join(LOG_DIR, "workers")
        _os.makedirs(_worker_log_dir, exist_ok=True)
        _wname = ""
        try:
            with db_lock:
                c2 = db.cursor()
                c2.execute("SELECT name, device_name FROM runtime_credentials WHERE id=?", (credential_id,))
                row = c2.fetchone()
                if row:
                    _wname = row[1] or row[0] or f"worker-{credential_id}"
        except Exception:
            _wname = f"worker-{credential_id}"
        _wf = _os.path.join(_worker_log_dir, f"{credential_id}.log")
        with open(_wf, "a", encoding="utf-8") as _wf_fp:
            for ll in body.log_lines:
                _entry = {
                    "ts": ll.ts or now,
                    "level": ll.level,
                    "component": "worker",
                    "request_id": "-",
                    "message": ll.message,
                    "worker_id": credential_id,
                    "worker_name": _wname,
                }
                _wf_fp.write(_json.dumps(_entry, ensure_ascii=False) + "\n")
        _fb_rid = _log_line_rid_fallback(body.runtime_ids)
        _log_ingest = {"received": len(body.log_lines), "stored": 0,
                       "failed": len(body.log_lines), "ok": False}
        try:
            import re as _re
            from src.domains.insight import public as _obs_public
            from src.domains.insight.observability.logs import extract_runtime_id as _extract_rid
            _engine_label = _re.compile(r"engine:([A-Za-z0-9_.\-]+)")
            _rid_by_name: dict[str, int] = {}

            def _rid_for_log(_msg: str) -> int:
                _rid = _extract_rid(_msg)
                if _rid:
                    return _rid
                _m = _engine_label.search(_msg)
                if not _m:
                    return _fb_rid
                _name = _m.group(1)
                if _name not in _rid_by_name:
                    try:
                        from src.domains.runtime.engine.instances import resolve_instance_id
                        _rid_by_name[_name] = int(resolve_instance_id(_name) or 0)
                    except Exception:
                        _rid_by_name[_name] = 0
                return _rid_by_name[_name] or _fb_rid

            _recs = [{"ts": (ll.ts or now), "level": ll.level, "component": "worker",
                      "msg": ll.message, "source": _wname or f"worker-{credential_id}",
                      "task_id": ll.task_id or "",
                      "runtime_id": (ll.runtime_id or 0) or _rid_for_log(ll.message or "")}
                     for ll in body.log_lines]
            _ingested = _obs_public.ingest_logs_result(
                _recs, default_source=_wname or f"worker-{credential_id}")
            _log_ingest.update({
                "stored": int(_ingested.get("stored") or 0),
                "failed": int(_ingested.get("failed") or 0),
                "ok": bool(_ingested.get("ok")),
            })
            if _ingested.get("error"):
                _log_ingest["error"] = str(_ingested.get("error"))[:200]
        except Exception as _ole:
            log.warning(f"obs_log worker ingest failed: {_ole}")
            _log_ingest["error"] = str(_ole)[:200]

    _declared_fields = getattr(body, "model_fields_set", ())
    if "capabilities" in _declared_fields or "worker_version" in _declared_fields:
        try:
            from src.domains.runtime.public import persist_worker_capabilities
            persist_worker_capabilities(credential_id, body.capabilities,
                                        str(getattr(body, "worker_version", "") or ""))
        except Exception as _cap_e:
            log.warning(f"runtime_heartbeat: capability persist skipped "
                        f"credential={credential_id}: {_cap_e}")

    from src.kernel.worker_package import published_worker_version
    _latest_ver = published_worker_version()

    _wake_claims: list[dict] = []
    if not body.upgrading:
        try:
            from src.domains.runtime.engine.local_claimer import take_directed_wake
            _wake_claims = take_directed_wake(body.runtime_ids)
        except Exception as _wce:
            log.debug(f"heartbeat: directed claim wake skipped: {_wce}")
    _wake_claim_runtimes = [int(_c.get("runtime_id") or 0) for _c in _wake_claims
                            if _c.get("task_id")]

    _resp = {"status": "ok", "cancelled_tasks": cancelled_tasks, "latest_version": _latest_ver,
             "wake_claim_runtimes": _wake_claim_runtimes, "wake_claims": _wake_claims,
             "max_concurrent": _cred_max, "log_ingest": _log_ingest}
    if _corrected is not None:
        _resp["corrected_max_concurrent"] = _corrected
    return _resp


@router.get("/admin/event-bus", operation_id="runtime_event_bus", summary="Event bus debug")
def event_bus_debug(user: dict = Depends(require_platform_admin)):
    from src.api.event_bus import get_event_bus
    bus = get_event_bus()
    return {
        "history": bus.get_history(),
        "listeners": {k: len(v) for k, v in bus._listeners.items()},
        "total_events": len(bus.get_history()),
    }



@router.get("/admin/machine-health", operation_id="runtime_machine_health", summary="Machine health overview", description="Machine health overview for all engines: {runtime_id, name, health_score, total_tasks, failed_tasks, consecutive_failures, failure_rate, health_abnormal, health_reason, last_failure_at, ...}. Issue #498: health_abnormal/health_reason expose the unified abnormality verdict (heartbeat_lost > consecutive_failures > low_score) with small-sample exemption and failure decay self-heal.")
def machine_health_overview(user: dict = Depends(require_platform_admin)):
    from src.domains.runtime.engine.health_scorer import get_all_health_scores
    from src.domains.runtime.engine.instances import runtime_instance_names
    scores = get_all_health_scores()
    _names = runtime_instance_names([s.get("runtime_id", 0) for s in scores])
    for s in scores:
        s["engine_name"] = _names.get(int(s.get("runtime_id", 0) or 0), "")
    _attach_dispatch_block(scores)
    return {"engines": scores}


@router.post("/admin/machine-health/{runtime_id}/recalc",
             operation_id="runtime_machine_health_recalc",
             summary="Recalculate runtime health score",
             description="Issue #7470 explicit recovery entry: force-recomputes the runtime health score from current heartbeat/probe state so a stuck zero-score engine recovers once its heartbeat is back; degraded (transient probe failure / concurrent occupancy) keeps the previous score. Read-only against task history, does not write the health-reset pardon point.")
@audited
def machine_health_recalc(runtime_id: int, request: Request,
                          user: dict = Depends(require_runtime_owner_or_admin)):
    from src.domains.runtime.engine.health_scorer import (
        get_health_score, metrics_machine_health_recalc)
    previous = get_health_score(runtime_id, allow_compute=False) or {}
    data = get_health_score(runtime_id, force_refresh=True)
    if not data:
        metrics_machine_health_recalc("not_found")
        raise HTTPException(status_code=404,
                            detail={"code": 404, "message": "引擎不存在"})
    metrics_machine_health_recalc("ok")
    reason = data.get("health_degrade_reason") or data.get("health_reason") or ""
    log.info(f"runtime health recalc: runtime={runtime_id} "
             f"score={data.get('health_score')} alive={data.get('heartbeat_alive')} "
             f"degraded={data.get('health_degraded')} reason={reason}")
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("engine_health_recalc", operator_id=user.get("id") or 0,
                   ip=_client_ip(request),
                   detail={"runtime_id": runtime_id,
                           "operator": user.get("username") or "",
                           "old_score": previous.get("health_score"),
                           "new_score": data.get("health_score"),
                           "reason": reason,
                           "source": "runtime_machine_health_recalc"})
    except Exception as _ae:
        log.warning(f"Runtime health recalc audit failed: rid={runtime_id}: {_ae}")
    return {"runtime_id": runtime_id,
            "health_score": data.get("health_score"),
            "heartbeat_alive": data.get("heartbeat_alive"),
            "health_abnormal": data.get("health_abnormal"),
            "health_reason": data.get("health_reason"),
            "health_degraded": data.get("health_degraded", False),
            "health_degrade_reason": data.get("health_degrade_reason", "")}


def _cache_env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v >= 0 else default
    except (TypeError, ValueError):
        return default


def _cache_env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default



_DISPATCH_BLOCK_CACHE: dict[int, tuple[float, dict]] = {}
_DISPATCH_BLOCK_CACHE_LOCK = threading.Lock()
_DISPATCH_BLOCK_CACHE_TTL = _cache_env_float(
    "MACHINE_HEALTH_DISPATCH_CACHE_TTL", 5.0)
_DISPATCH_BLOCK_CACHE_MAX = _cache_env_int(
    "MACHINE_HEALTH_DISPATCH_CACHE_MAX", 1024)


def _dispatch_block_unavailable_fields() -> dict:
    _pres = _dispatch_block_fallback("health_unavailable")
    return {
        "dispatch_blocked": True,
        "dispatch_block_reason": "health_unavailable",
        "dispatch_block_detail": {"query_failed": True},
        "dispatch_block_label_key": _pres["label_key"],
        "dispatch_block_detail_key": _pres["detail_key"],
        "dispatch_block_detail_params": _pres["detail_params"],
    }


def _mark_dispatch_block_unavailable(rows: list[dict]) -> None:
    _fields = _dispatch_block_unavailable_fields()
    for s in rows or []:
        s.update({
            **_fields,
            "dispatch_block_detail": {"query_failed": True},
            "dispatch_block_detail_params":
                dict(_fields["dispatch_block_detail_params"]),
        })


def _attach_dispatch_block(rows: list[dict]) -> None:
    import time as _time
    try:
        from src.domains.runtime.engine.dispatch_decision import (
            evaluate_engine_dispatch_batch)
        from src.domains.runtime.public import (
            machine_health_capacity_reader)
    except Exception as _ie:
        log.warning(f"machine-health: dispatch decision import failed: {_ie}")
        _mark_dispatch_block_unavailable(rows)
        return
    _now = _time.monotonic()
    _pending: list[tuple[dict, int]] = []
    for s in rows or []:
        rid = s.get("runtime_id")
        if not rid:
            continue
        _rid = int(rid)
        if _DISPATCH_BLOCK_CACHE_TTL > 0:
            with _DISPATCH_BLOCK_CACHE_LOCK:
                _hit = _DISPATCH_BLOCK_CACHE.get(_rid)
            if _hit and (_now - _hit[0]) < _DISPATCH_BLOCK_CACHE_TTL:
                s.update(_hit[1])
                continue
        _pending.append((s, _rid))
    if not _pending:
        return
    _health_rows = {int(s.get("runtime_id")): s
                    for s in rows or [] if s.get("runtime_id")}
    try:
        _decs = evaluate_engine_dispatch_batch(
            [_rid for _, _rid in _pending], allow_compute=False,
            provider_capacity_reader=machine_health_capacity_reader,
            health_rows=_health_rows)
    except Exception as _e:
        log.warning(f"machine-health: dispatch decision batch failed: {_e}")
        _mark_dispatch_block_unavailable([s for s, _rid in _pending])
        return
    for s, _rid in _pending:
        _dec = _decs.get(_rid) or {}
        _payload = {
            "dispatch_blocked": bool(_dec.get("dispatch_blocked")),
            "dispatch_block_reason": _dec.get("dispatch_block_reason") or "",
            "dispatch_block_detail": _dec.get("dispatch_block_detail") or {},
            "dispatch_block_label_key": _dec.get("dispatch_block_label_key") or "",
            "dispatch_block_detail_key": _dec.get("dispatch_block_detail_key") or "",
            "dispatch_block_detail_params":
                _dec.get("dispatch_block_detail_params") or {},
            # worker（凭据）维度 active/max 与认领链同尺子暴露。
            "worker_active": _dec.get("worker_active"),
            "worker_max_concurrent": _dec.get("worker_max_concurrent") or 0,
        }
        if _DISPATCH_BLOCK_CACHE_TTL > 0:
            with _DISPATCH_BLOCK_CACHE_LOCK:
                if len(_DISPATCH_BLOCK_CACHE) >= _DISPATCH_BLOCK_CACHE_MAX:
                    _DISPATCH_BLOCK_CACHE.clear()
                _DISPATCH_BLOCK_CACHE[_rid] = (_now, _payload)
        s.update(_payload)


@router.get("/admin/machine-health/{runtime_id}", operation_id="runtime_machine_health_detail", summary="Single runtime health detail", description="Health detail for a single engine. Issue #498: includes health_abnormal/health_reason (unified verdict), failed_tasks_effective (decayed-window failures) and last_failure_at for self-heal observability. Issue #6770: a worker session (tk_) reads only the runtime its own task runs on. Issue #6831: the payload now states its counting caliber — stats_window_days / stats_window_start / counted_statuses / excluded_failure_categories — and last_failure_task_id, so health.total_tasks and last_failure_at can be reconciled with the enumerable task rows (the task list view is unfiltered by task status and includes rows outside the health window).")
def machine_health_detail(runtime_id: int, user: dict = Depends(require_runtime_read)):
    ensure_session_runtime_read(user, runtime_id)
    with _domain_cursor("runtime") as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "runtime not found"})
    from src.domains.runtime.engine.health_scorer import get_health_score
    from src.domains.runtime.engine.instances import runtime_instance_name
    data = get_health_score(runtime_id, force_refresh=True)
    data["engine_name"] = runtime_instance_name(runtime_id)
    _attach_dispatch_block([data])
    return data


@router.post("/admin/batch-recover", operation_id="runtime_batch_recover", summary="Batch recover stale tasks")
@audited
def batch_recover_stale_tasks_api(user: dict = Depends(require_platform_admin)):
    from src.domains.runtime.engine.service import batch_recover_stale_tasks
    result = batch_recover_stale_tasks()
    return result


class RuntimeClaimBody(BaseModel):
    supports_obs_url: bool = False
    prefer_fallback: bool = False
    expected_task_id: str = ""
    expected_event_seq: int = 0
    allow_queue: bool = False
    wait_seconds: float = 0.0

    @model_validator(mode="after")
    def _expected_pair(self):
        if bool(self.expected_task_id) != bool(self.expected_event_seq):
            raise ValueError(
                "expected_task_id and expected_event_seq must be provided together")
        return self


RUNTIME_CLAIM_HOLD_RECHECK_SECONDS = 3.0
RUNTIME_CLAIM_MAX_WAIT_SECONDS = 60.0


def _claim_wait_seconds(body: RuntimeClaimBody | None) -> float:
    if body is None:
        return 0.0
    try:
        requested = float(getattr(body, "wait_seconds", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(requested, RUNTIME_CLAIM_MAX_WAIT_SECONDS))


def _claim_has_work(resp) -> bool:
    return bool(isinstance(resp, dict) and (resp.get("task") or resp.get("scan_request")))


async def _claim_with_hold(attempt, wait_seconds: float):
    if wait_seconds <= 0:
        return await attempt()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        resp = await attempt()
        if _claim_has_work(resp):
            return resp
        remaining = deadline - loop.time()
        if remaining <= 0:
            return resp
        await asyncio.sleep(min(RUNTIME_CLAIM_HOLD_RECHECK_SECONDS, remaining))


def _require_runtime_admin(runtime_id: int, user: dict) -> None:
    auth_type = user.get("auth_type", "jwt")
    if is_worker_or_api_key(user):
        return
    with _runtime_cursor() as c:
        c.execute("SELECT scope, owner_id, repo_key FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    if _is_platform_admin_user(user):
        return
    scope, owner_id, repo_key = row[0] or "global", row[1] or "", row[2] or ""
    if scope == "user":
        if owner_id and owner_id == str(user.get("id") or ""):
            return
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅引擎 owner 可修改该引擎配置"})
    if scope == "repo":
        try:
            from src.api.deps import check_repo_access
            check_repo_access(user, repo_key)
            return
        except Exception:
            pass
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅仓库托管人可修改该引擎配置"})


def _require_runtime_owned(runtime_id: int, credential_id: int) -> None:
    try:
        _cid = int(credential_id or 0)
    except (TypeError, ValueError):
        _cid = 0
    if _cid <= 0:
        return
    with _domain_cursor("runtime") as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=? AND credential_id=?",
                  (runtime_id, _cid))
        if not c.fetchone():
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "runtime not owned by this credential"})


def _task_skill_allow_user(task: dict) -> bool:
    from src.domains.runtime.engine.service import task_skill_allow_user
    return task_skill_allow_user(task)


def _resolve_task_skill_object_key(task: dict) -> str:
    skill = (task.get("skill") or "").strip()
    if not skill:
        return ""
    from src.domains.mgmt.public import resolve_skill_id, get_skill_object_key, get_skill_by_id
    _allow_user = _task_skill_allow_user(task)
    _skill_id = task.get("skill_id") or 0
    _task_repo = task.get("repo_key") or ""
    _task_uid = task.get("user_id") or ""
    if _skill_id:
        _sk = get_skill_by_id(_skill_id)
        if _sk:
            return _sk.get("file_path") or ""
        _sid = resolve_skill_id(skill, repo_key=_task_repo, user_id=_task_uid,
                                allow_user=_allow_user)
        return get_skill_object_key(_sid) if _sid else ""
    _sid = resolve_skill_id(skill, repo_key=_task_repo, user_id=_task_uid,
                            allow_user=_allow_user)
    return get_skill_object_key(_sid) if _sid else ""


def _attach_skill_obs(task: dict) -> None:
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        if _storage is None:
            return
        skill = (task.get("skill") or "").strip()
        if not skill:
            return
        _okey = _resolve_task_skill_object_key(task)
        if not _okey:
            try:
                from src.domains.mgmt.public import resolve_official_checker_skill
                # Issue #6837：仅 official 档/无档位旧载荷允许官方回退；user/repo 绑定档
                # 主来源缺失走 degraded + FALLBACK.md，不下发同名/检查器官方包。
                from src.domains.runtime.engine.skill_materialize import (
                    official_fallback_allowed)
                if official_fallback_allowed(task.get("skill_scope") or ""):
                    _fb = resolve_official_checker_skill(task.get("agent_type") or "")
                    if _fb and _fb.get("file_path"):
                        _okey = _fb.get("file_path")
                        task["skill_fallback"] = {
                            "skill_name": _fb.get("skill_name"),
                            "skill_id": _fb.get("id") or 0,
                        }
                        log.info(f"claim skill fallback: '{skill}' not found, agent_type="
                                 f"{task.get('agent_type')} -> official checker "
                                 f"'{_fb.get('skill_name')}' (id={_fb.get('id')})")
            except Exception as _fb_e:
                log.warning(f"claim skill fallback resolve failed: {_fb_e}")
        if not _okey:
            return
        ttl = int(os.environ.get("RUNTIME_SKILL_URL_TTL", "1800"))
        task["skill_key"] = _okey
        task["skill_obs_url"] = _storage.temporary_url(_okey, expires=ttl)
        task["mode"] = "obs"
    except Exception as e:
        log.warning(f"attach skill_obs failed: {e}")


def _attach_skill_scope_meta(task: dict) -> None:
    try:
        if not (task.get("skill") or "").strip():
            return
        _sid = int(task.get("skill_id") or 0)
        if not _sid:
            return
        from src.domains.mgmt.public import get_skill_by_id
        _sk = get_skill_by_id(_sid) or {}
        if _sk.get("scope"):
            task["skill_scope"] = _sk.get("scope") or ""
        if _sk.get("owner_id"):
            task["skill_owner"] = _sk.get("owner_id") or ""
        if _sk.get("skill_path"):
            task["skill_path"] = _sk.get("skill_path") or ""
    except Exception as e:
        log.warning(f"attach skill scope meta failed: {e}")


def _request_base_url(request) -> str:
    if request is None:
        return ""
    try:
        host = (request.headers.get("host") or "").strip()
    except Exception:
        return ""
    if not host:
        return ""
    try:
        from src.domains.mgmt.public import (
            get_configured_server_base_url,
            resolve_trusted_base_url,
        )
        try:
            fwd_host = (request.headers.get("x-forwarded-host") or "").strip()
        except Exception:
            fwd_host = ""
        try:
            fwd_proto = (request.headers.get("x-forwarded-proto") or "").strip()
        except Exception:
            fwd_proto = ""
        if not fwd_proto:
            try:
                fwd_proto = request.url.scheme or "http"
            except Exception:
                fwd_proto = "http"
        base = resolve_trusted_base_url(host, fwd_host, fwd_proto)
        if base:
            return base
        return (get_configured_server_base_url() or "").rstrip("/")
    except Exception:
        return ""


@router.post("/runtimes/{runtime_id}/tasks/claim")
async def runtime_claim(runtime_id: int, request: Request, body: RuntimeClaimBody | None = None,
                        credential_id: int = Depends(_require_credential)):
    async def _attempt():
        return await asyncio.to_thread(_claim_once, runtime_id, request, body, credential_id)

    return await _claim_with_hold(_attempt, _claim_wait_seconds(body))


def _claim_once(runtime_id: int, request: Request, body: RuntimeClaimBody | None,
                credential_id: int):
    _require_runtime_owned(runtime_id, credential_id)
    task = service.claim(
        runtime_id,
        expected_task_id=(body.expected_task_id or None) if body else None,
        expected_event_seq=(body.expected_event_seq or None) if body else None,
    )
    scan_request = False
    if not task:
        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT pending_skill_scan FROM agent_runtimes WHERE id=? AND credential_id=?",
                          (runtime_id, credential_id))
                _row = c.fetchone()
                if _row and _row[0]:
                    scan_request = True
        except Exception:
            pass
    if task:
        _base = _request_base_url(request)
        if _base:
            _prev = str(task.get("server_url") or "")
            if _prev and _prev != _base:
                log.info(f"claim: server_url 按 worker 实际访问地址回填 {_prev} -> {_base}")
            task["server_url"] = _base
        _attach_skill_scope_meta(task)
        if body and body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}


@router.get("/runtimes/{runtime_id}/tags")
async def runtime_get_tags(runtime_id: int, credential_id: int = Depends(_require_credential)):
    return await asyncio.to_thread(_get_tags_impl, runtime_id, credential_id)


def _get_tags_impl(runtime_id: int, credential_id: int):
    _require_runtime_owned(runtime_id, credential_id)
    from src.kernel import db_registry as _dbreg
    tags = []
    try:
        with _dbreg.cursor("runtime") as c:
            c.execute(
                "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                "AND tag NOT LIKE '%:%' ORDER BY tag",
                (runtime_id,)
            )
            tags = [r[0] for r in c.fetchall()]
    except RuntimeError:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            try:
                c.execute(
                    "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                    "AND tag NOT LIKE '%:%' ORDER BY tag",
                    (runtime_id,)
                )
                tags = [r[0] for r in c.fetchall()]
            except Exception:
                tags = []
    except Exception:
        tags = []
    return {"tags": tags}



ENV_ASSEMBLY_DB_LOCK = "ENV_ASSEMBLY_DB_LOCK"
ENV_ASSEMBLY_INTERNAL = "ENV_ASSEMBLY_INTERNAL"
LLM_CRED_MISSING = "LLM_CRED_MISSING"

_LLM_STAGE_ALIAS = {
    "runtime_engine_lookup": "runtime_lookup",
    "provider_scope_resolve": "scope_route",
    "select_llm_cred": "cred_select",
}

_ENV_ASSEMBLY_DB_LOCK_MARKERS = (
    "database is locked", "database table is locked", "lock wait timeout",
)


def _classify_env_assembly_exc(exc) -> str:
    text = str(exc or "").lower()
    if any(marker in text for marker in _ENV_ASSEMBLY_DB_LOCK_MARKERS):
        return ENV_ASSEMBLY_DB_LOCK
    return ENV_ASSEMBLY_INTERNAL


def _record_env_assembly_failure(task_id: str, stage: str, exc, error_code: str):
    _msg = (f"env assembly failed: task_id={task_id} stage={stage} "
            f"error_type={type(exc).__name__} error_code={error_code}: {exc}")
    log.error(f"task_env: env assembly failed: task_id={task_id} stage={stage} "
              f"error_type={type(exc).__name__} error_code={error_code}: {exc}")
    try:
        service.report_messages(task_id, [{"type": "error", "data": _msg}])
    except Exception as _re:
        log.warning(f"task_env: env assembly failure record drop task_id={task_id}: {_re}")


def _assemble_llm_credentials(env: dict, task_id: str, user_id, task_repo_key: str,
                              meta: dict | None = None):
    import time as _time
    _backoff = max(0.0, float(os.environ.get("GRAPE_ENV_ASSEMBLY_RETRY_BACKOFF_SECONDS", "1.5")))
    _attempt = 0
    while True:
        _stage = "runtime_engine_lookup"
        try:
            engine_type = ""
            with _runtime_cursor() as _ri_c:
                _ri_c.execute(
                    "SELECT r.runtime_info FROM agent_tasks t "
                    "LEFT JOIN agent_runtimes r ON t.runtime_id=r.id "
                    "WHERE t.id=?",
                    (task_id,),
                )
                _ri_row = _ri_c.fetchone()
            if _ri_row and _ri_row[0]:
                try:
                    _ri = json.loads(_ri_row[0])
                    engine_type = _ri.get("engine_type", "") or ""
                except Exception:
                    pass

            _stage = "provider_scope_resolve"
            _llm_mode, _llm_repo_key = "user", ""
            try:
                from src.domains.runtime.agents.llm_availability import resolve_llm_scope
                with db_lock:
                    c = db.cursor()
                    c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
                    _t_row = c.fetchone()
                    _rid_scope = int((_t_row[0] if _t_row else 0) or 0)
                    _scope = resolve_llm_scope(c, _rid_scope, task_repo_key or "")
                _llm_mode = str(_scope.get("mode") or "user")
                _llm_repo_key = str(_scope.get("repo_key") or "")
            except Exception:
                pass

            _stage = "select_llm_cred"
            from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred_ex
            with db_lock:
                c = db.cursor()
                _llm_row, _cred_source = select_llm_cred_ex(
                    c, user_id, engine_type, mode=_llm_mode, repo_key=_llm_repo_key,
                    meta=meta)
            if _llm_row:
                env["_LLM_PROVIDER"], env["_LLM_API_KEY"], env["_LLM_BASE_URL"], env["_LLM_MODEL"] = _llm_row
                env["llm_cred_source"] = _cred_source or _llm_mode
                env["llm_scope"] = _llm_mode
                if meta is not None:
                    meta["model"] = str(env.get("_LLM_MODEL") or "")
                    meta["provider"] = str(env.get("_LLM_PROVIDER") or "")
                return None
            _src_zh = "仓库设置" if _llm_mode == "repo" else ("管理台 → 系统 LLM 凭据" if _llm_mode == "global" else "用户设置")
            _source_out = "repo" if _llm_mode == "repo" else ("system" if _llm_mode == "global" else "user")
            _level = "系统级" if _llm_mode == "global" else ("仓库级" if _llm_mode == "repo" else "个人级")
            return {"llm_cred_missing": True, "llm_cred_source": _source_out,
                    "error_code": LLM_CRED_MISSING,
                    "llm_cred_hint": f"缺少 LLM 凭据：该任务使用{_level}沙箱平台，"
                                     f"请在【{_src_zh}】为引擎 {engine_type or 'common'} 配置后重试"}
        except Exception as _e:
            _code = _classify_env_assembly_exc(_e)
            _record_env_assembly_failure(task_id, _stage, _e, _code)
            if _code == ENV_ASSEMBLY_DB_LOCK and _attempt == 0:
                _attempt += 1
                log.info(f"task_env: env assembly db lock retry task_id={task_id} "
                         f"attempt={_attempt} backoff={_backoff}s")
                _time.sleep(_backoff)
                continue
            from src.domains.runtime.engine.dependency_check import LLMCredentialInjectionError
            _inj = LLMCredentialInjectionError(task_id=task_id,
                                              stage=_LLM_STAGE_ALIAS.get(_stage, _stage),
                                              source="env_error", cause=type(_e).__name__)
            log.warning(_inj.log_line())
            return {"llm_cred_missing": True, "llm_cred_source": "env_error",
                    "env_error": True, "error_code": _code,
                    "env_assembly_stage": _stage,
                    "llm_cred_stage": _inj.stage, "llm_cred_cause": _inj.cause,
                    "llm_cred_hint": "任务环境准备失败（LLM 凭据注入阶段），请查看平台日志后重试"}


from src.kernel.env_values import env_flag_on as _broker_env_flag_on


def _apply_broker_token_server_side(env: dict, task_id: str, engine_type: str) -> bool:
    from src.domains.runtime.agents.sandbox.llm_broker import apply_broker_env
    if not env.get("_LLM_API_KEY"):
        return False
    server_url = env.get("GRAPE_SERVER_URL", "")
    from src.domains.runtime.llm_broker_settings import resolve_target
    try:
        mode, target, reason = resolve_target(server_url)
    except Exception as _e:
        log.error(f"task_env: llm broker settings unreadable task={task_id}: {_e} — fail closed")
        return False
    if reason == "off":
        log.info(f"task_env: llm broker mode=off → direct (real key passed through) task={task_id}")
        return True
    if not target and not reason:
        try:
            from src.kernel.prompt_builder import resolve_task_server_env as _rtse
            _m2, target, reason = resolve_target(_rtse().get("GRAPE_SERVER_URL", ""))
        except Exception:
            target = ""
    if reason or not target:
        log.error(f"task_env: llm broker on but dataplane target unresolvable task={task_id} "
                  f"mode={mode} reason={reason or 'empty target'} — fail closed")
        return False
    from src.domains.runtime import llm_broker_tokens
    try:
        proxy_token = llm_broker_tokens.issue_token(task_id, engine_type or "worker")
    except Exception as _e:
        log.error(f"task_env: llm broker random token issue failed task={task_id}: {_e}")
        return False
    if apply_broker_env(env, proxy_token, target, task_id):
        env["GRAPE_LLM_BROKER_ENABLED"] = "1"
        log.info(f"task_env: llm broker applied server-side task={task_id} (key swapped for token)")
        return True
    return False


@router.get("/tasks/{task_id}/env")
def runtime_task_env(task_id: str, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    import json as _json
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine.service import _collect_server_env
    with db_lock:
        c = db.cursor()
        c.execute("SELECT user_id, account, repo_key FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="not found")
    user_id, account, task_repo_key = row[0] or 0, row[1] or "", row[2] or ""
    env = _collect_server_env(user_id, account)
    _task_runtime_id = 0
    _task_agent_type = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id, agent_type FROM agent_tasks WHERE id=?", (task_id,))
            _r = c.fetchone()
            _task_runtime_id = (_r[0] or 0) if _r else 0
            _task_agent_type = (_r[1] or "") if _r else ""
    except Exception:
        pass
    try:
        from src.kernel.prompt_builder import resolve_task_server_env
        env.update(resolve_task_server_env(_task_runtime_id))
    except Exception as _base_e:
        log.warning(f"runtime_task_env service base resolve failed for task={task_id}: {_base_e}")
    # 会话 token 与 shell 环境快照同步——valid 时复用快照 token，
    # 失效/轮换时签发新 token 并回写 agent_tasks.env_extra，随后返回给 worker。
    # 只同步 GRAPE_SESSION_TOKEN，不覆盖任务快照中的其它显式 env
    # （如 GRAPE_CLI_MODE），避免超出 Spec 范围改变 CLI 作用域语义。
    from src.domains.runtime.engine.service import prepare_task_session_token_for_env
    session_token = prepare_task_session_token_for_env(task_id, env)
    # 跨场景转交后，任务快照中的 GRAPE_SCENE_ID 可能仍是源场景；
    # 执行前按 Issue 当前归属场景（issues detail.scene_id 同源）校正，PR 订阅任务保留订阅语义。
    try:
        from src.domains.runtime.pipeline.event_pipeline import reconcile_task_scene_env
        reconcile_task_scene_env(task_id, env)
    except Exception as _scene_e:
        log.warning(f"runtime_task_env scene reconcile failed for task={task_id}: {_scene_e}")

    _env_extra_included = False
    _ee_env: dict = {}
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra_with_status
        with db_lock:
            c = db.cursor()
            c.execute("SELECT env_extra FROM agent_tasks WHERE id=?", (task_id,))
            _er = c.fetchone()
        _raw_ee = (_er[0] if _er else "") or ""
        if _raw_ee:
            _ee_env, _ee_status = decrypt_env_extra_with_status(
                _raw_ee, task_id=task_id, row_kind="agent_tasks",
                plaintext_policy="report", credential_id=credential_id)
            if isinstance(_ee_env, dict) and not _ee_status:
                _env_extra_included = True
            else:
                _ee_env = {}
    except Exception as _ee_err:
        log.warning(f"runtime_task_env: env_extra merge failed task={task_id}: {_ee_err}")
    if _env_extra_included and isinstance(_ee_env, dict):
        if session_token:
            _ee_env["GRAPE_SESSION_TOKEN"] = session_token
        else:
            _ee_env.pop("GRAPE_SESSION_TOKEN", None)
    # Issue #6913：任务环境组装是默认未绑定场景（engine_runtime_ids=[]）的实际执行点——
    # 派发期池为空时 reconcile 无法确定目标，这里按任务的真实 runtime 把节点声明合并进
    # desired_plugins，覆盖默认配置。失败不阻断 env 下发。
    _scene_6913 = str(env.get("GRAPE_SCENE_ID") or "").strip()
    if _scene_6913 and _task_runtime_id:
        try:
            from src.domains.runtime.engine.plugin_state import reconcile_declared_plugins
            reconcile_declared_plugins(
                [_task_runtime_id], _scene_6913, repo_key=task_repo_key,
                agent_type=_task_agent_type, user_id=str(user_id or 0))
        except Exception as _plg_e:  # noqa: BLE001 - 插件 reconcile 失败不得阻断任务执行
            log.warning(f"runtime_task_env plugin reconcile failed for task={task_id}: {_plg_e}")

    _llm_payload = _assemble_llm_credentials(env, task_id, user_id, task_repo_key)
    if _llm_payload is not None:
        return {"env": env, "env_extra_included": _env_extra_included, "env_extra_plain": _ee_env, **_llm_payload}
    _engine_type = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT r.runtime_info FROM agent_tasks t "
                      "LEFT JOIN agent_runtimes r ON t.runtime_id=r.id WHERE t.id=?",
                      (task_id,))
            _ri = c.fetchone()
        if _ri and _ri[0]:
            _engine_type = json.loads(_ri[0]).get("engine_type", "") or ""
    except Exception:
        pass
    if not _apply_broker_token_server_side(env, task_id, _engine_type):
        if env.get("_LLM_API_KEY"):
            env.pop("_LLM_API_KEY", None)
            return {"env": env, "env_extra_included": _env_extra_included, "env_extra_plain": _ee_env, "llm_cred_missing": True, "llm_cred_source": "env_error",
                    "env_error": True, "error_code": "LLM_BROKER_TOKEN_ISSUE_FAILED",
                    "llm_cred_hint": "任务环境准备失败（LLM broker 票据签发阶段），请查看平台日志后重试"}
    return {"env": env, "env_extra_included": _env_extra_included, "env_extra_plain": _ee_env}


def _load_autopilot_custom_fields(task_id: str, issue_id: str = "") -> tuple[list, bool]:
    try:
        from src.kernel.issue_ident import autopilot_task_id_from_issue_ref
        task_ref = autopilot_task_id_from_issue_ref(issue_id) if issue_id else 0
        if not task_ref:
            with _dbreg.read_cursor_for("runtime") as c:
                c.execute(
                    "SELECT task_id FROM autopilot_executions WHERE agent_task_id=? "
                    "ORDER BY id DESC LIMIT 1", (task_id,))
                row = c.fetchone()
            if not row or not row[0]:
                return [], False
            try:
                task_ref = int(row[0])
            except (TypeError, ValueError):
                return [], False
        from src.domains.mgmt import public as _mgmt_public
        raw = _mgmt_public.autopilot_task_custom_fields_any(task_ref)
        if raw is None:
            return [], False
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else raw
        return (parsed if isinstance(parsed, list) else []), False
    except Exception as e:
        log.warning(f"env-audit: load autopilot custom_fields failed task={task_id}: {e}")
        return [], True


@router.get("/tasks/{task_id}/env-audit", operation_id="runtime_task_env_audit",
            summary="Read-only custom_fields injection audit for a task",
            description="Issue #5456: field-level, read-only self-check of scene/autopilot custom_fields env injection. Returns per-field name/status/reason_code only (never values): not configured vs configured-but-injection-lost. `fields` is required (comma/space separated variable names).")
def runtime_task_env_audit(task_id: str,
                           fields: str = Query(..., description="逗号/空格分隔的待审计变量名（必填）"),
                           credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    requested = [x.strip() for x in str(fields or "").replace(",", " ").split() if x.strip()]
    if not requested:
        raise HTTPException(status_code=400,
                            detail={"code": 400, "message": "fields 不能为空，请显式传入待审计变量名"})
    return _audit_task_custom_fields(task_id, requested, credential_id)


def _audit_task_custom_fields(task_id: str, requested, credential_id: int) -> dict:
    with _dbreg.read_cursor_for("runtime") as c:
        row = c.execute(
            "SELECT repo_key, issue_id, agent_type, env_extra FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    repo_key, issue_id, agent_type, env_raw = (
        row[0] or "", row[1] or "", row[2] or "", row[3])
    from src.domains.runtime.engine.env_extra_security import (
        ENV_EXTRA_NOT_CONFIGURED,
        decrypt_env_extra_with_status,
    )
    env, env_status = decrypt_env_extra_with_status(
        env_raw, task_id=task_id, plaintext_policy="report",
        credential_id=credential_id)
    env_unreadable = bool(env_status) and env_status != ENV_EXTRA_NOT_CONFIGURED
    from src.kernel.issue_ident import is_autopilot_issue_ref
    from src.kernel.scene_custom_env import (
        FIELD_STATUS_INJECTED,
        FIELD_STATUS_INJECTED_EMPTY,
        FIELD_STATUS_INJECTION_LOST,
        FIELD_STATUS_NOT_CONFIGURED,
        FIELD_STATUS_REJECTED,
        FIELD_STATUS_SCOPE_EXCLUDED,
        FIELD_STATUS_UNKNOWN,
        FIELD_STATUS_REASON_AUDIT_UNAVAILABLE,
        audit_custom_field_injection,
        rejected_field_names,
        scope_excluded_field_names,
    )
    is_autopilot = is_autopilot_issue_ref(issue_id)
    degraded_reasons: list = []
    if env_unreadable:
        log.warning(f"env-audit: decrypt env_extra failed task={task_id} status={env_status}")
        degraded_reasons.append("env_decrypt_unavailable")
    scene_id = ""
    scene_fields: list = []
    if not is_autopilot:
        scene_id = str(env.get("GRAPE_SCENE_ID") or "").strip()
        if not scene_id:
            try:
                from src.api.session_store import resolve_scene_id
                scene_id = resolve_scene_id(repo_key, issue_id) or ""
            except Exception as e:
                log.warning(f"env-audit: resolve scene failed task={task_id} repo={repo_key}: {e}")
                degraded_reasons.append("scene_resolve_unavailable")
        if scene_id:
            try:
                from src.api.session_store import get_scene_advanced_options
                options = get_scene_advanced_options(repo_key, scene_id) or {}
                scene_fields = options.get("custom_fields", []) or []
            except Exception as e:
                log.warning(f"env-audit: load scene custom_fields failed task={task_id} "
                            f"scene={scene_id}: {e}")
                degraded_reasons.append("scene_config_unavailable")
    autopilot_fields: list = []
    if is_autopilot or not scene_id or not scene_fields:
        autopilot_fields, _ap_degraded = _load_autopilot_custom_fields(task_id, issue_id)
        if _ap_degraded:
            degraded_reasons.append("autopilot_config_unavailable")
    else:
        _ap_fields, _ap_degraded = _load_autopilot_custom_fields(task_id, issue_id)
        if _ap_degraded:
            degraded_reasons.append("autopilot_config_unavailable")
        elif _ap_fields:
            autopilot_fields = _ap_fields
    if autopilot_fields:
        scope_excluded: list = []
        configured = list(autopilot_fields)
    else:
        scope_excluded = scope_excluded_field_names(scene_fields, agent_type)
        configured = list(scene_fields)
    rejected = rejected_field_names(configured)
    audit = audit_custom_field_injection(
        requested, configured, env, scope_excluded_names=scope_excluded,
        rejected_names=rejected)
    if degraded_reasons:
        for _a in audit:
            _st = _a.get("status")
            if _st == FIELD_STATUS_NOT_CONFIGURED or (
                    _st == FIELD_STATUS_INJECTION_LOST and env_unreadable):
                _a["status"] = FIELD_STATUS_UNKNOWN
                _a["reason_code"] = FIELD_STATUS_REASON_AUDIT_UNAVAILABLE
    grouped: dict = {}
    for _a in audit:
        grouped.setdefault(_a.get("status") or "", []).append(_a["name"])

    def _names(status: str) -> list:
        return grouped.get(status, [])

    return {
        "task_id": task_id,
        "repo_key": repo_key,
        "scene_id": scene_id,
        "source": "autopilot" if (is_autopilot or autopilot_fields) else "scene",
        "degraded": bool(degraded_reasons),
        "degraded_reasons": degraded_reasons,
        "env_status": env_status,
        "agent_type": agent_type,
        "requested_fields": requested,
        "custom_fields": audit,
        "not_configured": _names(FIELD_STATUS_NOT_CONFIGURED),
        "injection_lost": _names(FIELD_STATUS_INJECTION_LOST),
        "scope_excluded": _names(FIELD_STATUS_SCOPE_EXCLUDED),
        "rejected": _names(FIELD_STATUS_REJECTED),
        "injected_empty": _names(FIELD_STATUS_INJECTED_EMPTY),
        "injected": _names(FIELD_STATUS_INJECTED),
        "unknown": _names(FIELD_STATUS_UNKNOWN),
    }


def _task_env_injection_diagnostic(task_id: str, credential_id: int) -> dict | None:
    try:
        from src.kernel.scene_custom_env import (
            FIELD_STATUS_REASON_AUDIT_UNAVAILABLE,
            SCENE_CUSTOM_FIELD_INJECTION_LOST)
        result = _audit_task_custom_fields(task_id, None, credential_id)
        lost = result.get("injection_lost") or []
        degraded = result.get("degraded") or False
        if not lost and not degraded:
            return None
        diag: dict = {"fields": lost}
        if lost:
            diag["reason_code"] = SCENE_CUSTOM_FIELD_INJECTION_LOST
        if degraded:
            diag["degraded"] = True
            diag["degraded_reasons"] = result.get("degraded_reasons") or []
            diag.setdefault("reason_code", FIELD_STATUS_REASON_AUDIT_UNAVAILABLE)
        return diag
    except Exception as e:
        log.warning(f"env-audit: task completion diagnostic failed task={task_id}: {e}")
        return None


@router.post("/runtimes/{runtime_id}/tasks/claim-by-tag/{tag}")
async def runtime_claim_by_tag(runtime_id: int, tag: str,
                               body: RuntimeClaimBody | None = None,
                               credential_id: int = Depends(_require_credential)):
    async def _attempt():
        return await asyncio.to_thread(_claim_by_tag_impl, runtime_id, tag, body, credential_id)

    return await _claim_with_hold(_attempt, _claim_wait_seconds(body))


def _claim_by_tag_impl(runtime_id: int, tag: str,
                       body: "RuntimeClaimBody | None", credential_id: int):
    _require_runtime_owned(runtime_id, credential_id)
    task = service.claim_by_tag(
        tag, runtime_id,
        expected_task_id=(body.expected_task_id or None) if body else None,
        expected_event_seq=(body.expected_event_seq or None) if body else None,
        allow_queue=bool(body.allow_queue) if body else False,
    )
    scan_request = False
    if not task:
        try:
            with _runtime_cursor() as c:
                c.execute("SELECT pending_skill_scan FROM agent_runtimes WHERE id=? AND credential_id=?",
                          (runtime_id, credential_id))
                _row = c.fetchone()
                if _row and _row[0]:
                    scan_request = True
        except Exception:
            pass
    if task:
        _attach_skill_scope_meta(task)
        if body and body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}



def _pending_scan_request(runtime_id: int, credential_id: int) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT pending_skill_scan FROM agent_runtimes WHERE id=? AND credential_id=?",
                  (runtime_id, credential_id))
        _row = c.fetchone()
        return bool(_row and _row[0])


@router.post("/runtimes/{runtime_id}/tasks/claim-bound")
def runtime_claim_bound(runtime_id: int, body: RuntimeClaimBody,
                        credential_id: int = Depends(_require_credential)):
    _require_runtime_owned(runtime_id, credential_id)
    if not body.expected_task_id or not body.expected_event_seq:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "claim-bound requires expected_task_id and expected_event_seq"})
    task = service.claim(runtime_id,
                         expected_task_id=body.expected_task_id,
                         expected_event_seq=body.expected_event_seq)
    scan_request = False
    if not task:
        scan_request = _pending_scan_request(runtime_id, credential_id)
    else:
        _attach_skill_scope_meta(task)
        if body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}


@router.post("/runtimes/{runtime_id}/tasks/claim-by-tag-bound/{tag}")
def runtime_claim_by_tag_bound(runtime_id: int, tag: str,
                               body: RuntimeClaimBody,
                               credential_id: int = Depends(_require_credential)):
    _require_runtime_owned(runtime_id, credential_id)
    if not body.expected_task_id or not body.expected_event_seq:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "claim-by-tag-bound requires expected_task_id and expected_event_seq"})
    task = service.claim_by_tag(tag, runtime_id,
                                expected_task_id=body.expected_task_id,
                                expected_event_seq=body.expected_event_seq)
    scan_request = False
    if not task:
        scan_request = _pending_scan_request(runtime_id, credential_id)
    else:
        _attach_skill_scope_meta(task)
        if body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}


@router.get("/runtimes/{runtime_id}/tasks/claim-capabilities")
def runtime_claim_capabilities(runtime_id: int,
                               credential_id: int = Depends(_require_credential)):
    _require_runtime_owned(runtime_id, credential_id)
    return {
        "runtime_id": runtime_id,
        "capabilities": {
            "bound_claim": True,
            "task_lookup": True,
        },
    }


@router.get("/runtimes/{runtime_id}/tasks/lookup")
def runtime_task_lookup(runtime_id: int,
                        expected_event_seq: int = 0,
                        credential_id: int = Depends(_require_credential)):
    _require_runtime_owned(runtime_id, credential_id)
    if not expected_event_seq or expected_event_seq <= 0:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "lookup requires a positive expected_event_seq"})
    task = service.lookup_task_by_event_seq(runtime_id, expected_event_seq)
    return {"task": task}



class RuntimeClaimBodyV2(RuntimeClaimBody):
    runtime_id: int = 0


class HeartbeatBodyV2(HeartbeatBody):
    engine_uids: list[str] = []


class CompleteBodyV2(CompleteBody):
    engine_uid: str = ""


class FailBodyV2(FailBody):
    engine_uid: str = ""


class ProgressBodyV2(ProgressBody):
    engine_uid: str = ""


def _lookup_fallback_runtime_id(fallback_runtime_id: int, credential_id: int) -> int:
    if not fallback_runtime_id:
        return 0
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id FROM agent_runtimes WHERE id=? AND credential_id=? LIMIT 1",
            (fallback_runtime_id, credential_id)).fetchone()
    return row[0] if row else 0


def _resolve_runtime_by_uid(engine_uid: str, fallback_runtime_id: int,
                            credential_id: int) -> int:
    uid = (engine_uid or "").strip().lower()
    if uid:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT id FROM agent_runtimes WHERE engine_uid=? AND credential_id=? LIMIT 1",
                (uid, credential_id)).fetchone()
        if row:
            return row[0]
        fallback_hit = _lookup_fallback_runtime_id(fallback_runtime_id, credential_id)
        _stale_uid.record_and_log(
            uid, credential_id, "resolve",
            f"v2 resolve: engine_uid not found (stale?): uid={uid} "
            f"credential={credential_id} fallback_runtime_id={fallback_runtime_id}"
            f"{' (fallback hit)' if fallback_hit else ' (no fallback)'}"
            f" — rate-limited: one ERROR per {_stale_uid.log_window_s():.0f}s"
            " per uid+credential; re-register to obtain a fresh uid",
            runtime_ids=(fallback_hit,) if fallback_hit else ())
        if fallback_hit:
            return fallback_hit
    else:
        fallback_hit = _lookup_fallback_runtime_id(fallback_runtime_id, credential_id)
        if fallback_hit:
            return fallback_hit
    raise HTTPException(status_code=404, detail={
        "code": "UNKNOWN_ENGINE_UID",
        "message": f"engine_uid '{uid or '(empty)'}' not found"
                   f"{' and runtime_id fallback missed' if fallback_runtime_id else ''}"
                   " (engine deleted or uid pending backfill; re-register to obtain a fresh uid)"})


def _require_runtime_owned_uid(engine_uid: str, credential_id: int) -> int:
    uid = (engine_uid or "").strip().lower()
    with _domain_cursor("runtime") as c:
        row = c.execute(
            "SELECT id FROM agent_runtimes WHERE engine_uid=? AND credential_id=? LIMIT 1",
            (uid, credential_id)).fetchone()
    if not row:
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": "engine_uid not owned by this credential"})
    return row[0]


def _claim_body_v1(body: RuntimeClaimBodyV2 | None) -> RuntimeClaimBody | None:
    if body is None:
        return None
    return RuntimeClaimBody(
        supports_obs_url=body.supports_obs_url,
        prefer_fallback=body.prefer_fallback,
        expected_task_id=body.expected_task_id,
        expected_event_seq=body.expected_event_seq,
        allow_queue=body.allow_queue,
        wait_seconds=body.wait_seconds)


def runtime_claim_v2(engine_uid: str, body: RuntimeClaimBodyV2 | None = None,
                     credential_id: int = 0,
                     request: Request = None):
    rid = _resolve_runtime_by_uid(engine_uid, body.runtime_id if body else 0, credential_id)
    return _claim_once(rid, request, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim")
async def runtime_claim_v2_http(engine_uid: str, body: RuntimeClaimBodyV2 | None = None,
                                credential_id: int = Depends(_require_credential),
                                request: Request = None):
    async def _attempt():
        return await asyncio.to_thread(runtime_claim_v2, engine_uid, body,
                                       credential_id, request)

    return await _claim_with_hold(_attempt, _claim_wait_seconds(body))


@router.post("/runtimes/uid/{engine_uid}/tasks/claim-by-tag/{tag}")
async def runtime_claim_by_tag_v2(engine_uid: str, tag: str,
                            body: RuntimeClaimBodyV2 | None = None,
                            credential_id: int = Depends(_require_credential)):
    rid = _resolve_runtime_by_uid(engine_uid, body.runtime_id if body else 0, credential_id)
    return await runtime_claim_by_tag(rid, tag, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim-bound")
def runtime_claim_bound_v2(engine_uid: str, body: RuntimeClaimBodyV2,
                           credential_id: int = Depends(_require_credential)):
    rid = _require_runtime_owned_uid(engine_uid, credential_id)
    return runtime_claim_bound(rid, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim-by-tag-bound/{tag}")
def runtime_claim_by_tag_bound_v2(engine_uid: str, tag: str,
                                  body: RuntimeClaimBodyV2,
                                  credential_id: int = Depends(_require_credential)):
    rid = _require_runtime_owned_uid(engine_uid, credential_id)
    return runtime_claim_by_tag_bound(rid, tag, _claim_body_v1(body), credential_id)


@router.get("/runtimes/uid/{engine_uid}/tasks/claim-capabilities")
def runtime_claim_capabilities_v2(engine_uid: str,
                                  credential_id: int = Depends(_require_credential)):
    rid = _require_runtime_owned_uid(engine_uid, credential_id)
    return {
        "runtime_id": rid,
        "engine_uid": (engine_uid or "").strip().lower(),
        "capabilities": {
            "bound_claim": True,
            "task_lookup": True,
            "uid_claim": True,
        },
    }


@router.post("/heartbeat-v2")
async def runtime_heartbeat_v2(body: HeartbeatBodyV2, request: Request,
                         credential_id: int = Depends(_require_credential)):

    def _resolve_uids() -> tuple[list[int], list[str]]:
        resolved_ids: list[int] = []
        stale_uids: list[str] = []
        with db_lock:
            c = db.cursor()
            for _uid in (body.engine_uids or []):
                uid = str(_uid or "").strip().lower()
                if not uid:
                    continue
                row = c.execute(
                    "SELECT id FROM agent_runtimes WHERE engine_uid=? AND credential_id=? LIMIT 1",
                    (uid, credential_id)).fetchone()
                if row:
                    resolved_ids.append(row[0])
                else:
                    stale_uids.append(uid)
        return resolved_ids, stale_uids

    resolved_ids, stale_uids = await asyncio.to_thread(_resolve_uids)
    for uid in stale_uids:
        _stale_uid.record_and_log(
            uid, credential_id, "heartbeat",
            f"heartbeat-v2: engine_uid not found (stale, no row created): "
            f"uid={uid} credential={credential_id} — rate-limited: one ERROR per "
            f"{_stale_uid.log_window_s():.0f}s per uid+credential; re-register to "
            "obtain a fresh uid",
            runtime_ids=body.runtime_ids or [])
    merged = list(resolved_ids)
    for rid in (body.runtime_ids or []):
        if rid not in merged:
            merged.append(rid)
    if stale_uids and not (body.runtime_ids or []):
        _stale_uid.record_heartbeat_lost(
            credential_id,
            f"heartbeat-v2: {len(stale_uids)} stale engine_uid(s) with no "
            f"runtime_ids fallback — heartbeat lost (uids={stale_uids} "
            f"credential={credential_id}); re-register to obtain fresh uids")
    v1_body = HeartbeatBody(**{**body.model_dump(), "runtime_ids": merged})
    resp = await runtime_heartbeat(v1_body, request, credential_id)
    resp["engine_uids_resolved"] = len(resolved_ids)
    resp["engine_uids_stale"] = len(stale_uids)
    return resp


def _validate_task_engine_uid(task_id: str, engine_uid: str) -> None:
    uid = (engine_uid or "").strip().lower()
    if not uid:
        return
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT engine_uid FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    task_uid = (row[0] or "").strip().lower() if row else ""
    if task_uid and task_uid != uid:
        raise HTTPException(status_code=403, detail={
            "code": "TASK_ENGINE_UID_MISMATCH",
            "message": f"task '{task_id}' belongs to engine_uid '{task_uid}', "
                       f"reported by '{uid}'"})


@router.post("/tasks/{task_id}/complete-v2")
def runtime_task_complete_v2(task_id: str, body: CompleteBodyV2,
                             credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    _validate_task_engine_uid(task_id, body.engine_uid)
    v1_body = CompleteBody(result_text=body.result_text, exit_code=body.exit_code,
                           session_id=body.session_id, work_dir=body.work_dir,
                           engine=body.engine, run_token=body.run_token,
                           task_errors=body.task_errors,
                           write_denied=body.write_denied)
    return runtime_task_complete(task_id, v1_body, credential_id)


@router.post("/tasks/{task_id}/fail-v2")
def runtime_task_fail_v2(task_id: str, body: FailBodyV2,
                         credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    _validate_task_engine_uid(task_id, body.engine_uid)
    v1_body = FailBody(error=body.error, failure_reason=body.failure_reason,
                       exit_code=body.exit_code, run_token=body.run_token,
                       error_code=body.error_code, task_errors=body.task_errors)
    return runtime_task_fail(task_id, v1_body, credential_id)


@router.post("/tasks/{task_id}/progress-v2")
def runtime_task_progress_v2(task_id: str, body: ProgressBodyV2,
                             credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    _validate_task_engine_uid(task_id, body.engine_uid)
    v1_body = ProgressBody(summary=body.summary, step=body.step, total=body.total)
    return runtime_task_progress(task_id, v1_body, credential_id)


@router.post("/tasks/{task_id}/skill-zip")
def runtime_task_skill_zip(task_id: str, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    skill = (task.get("skill") or "").strip()
    if not skill:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "task has no skill"})
    try:
        from src.domains.runtime.storage import get_skill_zip_bytes
        _okey = _resolve_task_skill_object_key(task)
        if not _okey:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "skill not on OBS"})
        _zip = get_skill_zip_bytes(_okey)
        if not _zip:
            raise HTTPException(status_code=502, detail={"code": 502, "message": "OBS fetch failed"})
        import base64 as _b64
        return {"zip_base64": _b64.b64encode(_zip).decode()}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"skill-zip fetch failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"fetch failed: {e}"})


@router.post("/tasks/{task_id}/start")
def runtime_task_start(task_id: str, body: TaskStartBody | None = None,
                       credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    t = service.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    _st = str(t.get("status") or "").strip().lower()
    if _st in ("completed", "failed", "cancelled", "timeout_failed"):
        raise HTTPException(status_code=409,
                            detail={"code": 409, "message": f"task already {_st}"})
    _owned, _why = service.task_owned_by_credential(task_id, credential_id)
    if not _owned:
        log.warning(f"task_start rejected: task={task_id} status={_st} "
                    f"credential_id={credential_id} reason={_why}")
        raise HTTPException(status_code=409,
                            detail={"code": 409,
                                    "message": f"task not claimable by this engine ({_why})"})
    _wi = (body.workspace_identity if body else None)
    if _wi and not _merge_workspace_identity(t, _wi):
        log.warning(f"task_start workspace_identity not merged task={task_id} "
                    f"event_seq={t.get('event_seq') or '-'}")
    if _st == "running" and str(t.get("started_at") or "").strip():
        return {"status": "running"}
    service.update_task_status(task_id, "running")
    return {"status": "running"}


@router.post("/tasks/{task_id}/progress")
def runtime_task_progress(task_id: str, body: ProgressBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    service.enqueue_async_report("progress", task_id, {"msg": body.summary, "step": body.step, "total": body.total})
    return {"status": "ok"}


@router.post("/tasks/{task_id}/messages")
def runtime_task_messages(task_id: str, body: MessagesBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if task and task.get("status") in ("failed", "cancelled", "completed"):
        raise HTTPException(status_code=410, detail={"code": 410, "message": f"task already {task.get('status')}"})
    _requeue_guarded = False
    if task and task.get("status") == "queued":
        try:
            _requeue_guarded = service.recently_force_requeued(task_id)
        except Exception as _ge:
            log.warning(f"auto-fix: requeue guard check failed for {task_id}: {_ge}")
    if task and task.get("status") in ("queued", "dispatched") and not _requeue_guarded:
        _msg_owned, _msg_why = service.task_owned_by_credential(task_id, credential_id)
        if _msg_owned:
            try:
                service.update_task_status(task_id, "running")
                log.info(f"auto-fix: task {task_id} status {task.get('status')} -> running (messages reported)")
            except Exception as e:
                log.warning(f"auto-fix: failed to update task {task_id} to running: {e}")
        else:
            log.warning(f"auto-fix skipped: task={task_id} status={task.get('status')} "
                        f"credential_id={credential_id} reason={_msg_why} "
                        f"(stale worker receipt on reassigned task)")
    _count = sum(1 for m in (body.messages or []) if isinstance(m, dict))
    _seq_start = service.peek_next_seq(task_id)
    _receipt = service.enqueue_async_report("messages", task_id, body.messages,
                                            seq_start=_seq_start, task=task)
    if isinstance(_receipt, dict) and _receipt.get("count"):
        return {"status": "ok", **_receipt}
    return {"status": "ok", "count": _count, "seq_start": _seq_start,
            "seq_end": _seq_start + _count - 1 if _count > 0 else _seq_start - 1}


@router.post("/tasks/{task_id}/usage")
def runtime_task_usage(task_id: str, body: UsageBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    usage = {
        "provider": body.provider, "model": body.model,
        "input": body.input, "output": body.output,
        "cache_read": body.cache_read or body.cache,
        "cache_write": body.cache_write, "reasoning": body.reasoning,
        "turn": body.turn, "cost_usd": body.cost_usd, "cost_status": body.cost_status,
    }
    try:
        from src.domains.insight.public import record_usage
        record_usage(task_id, [usage], source=body.source or "report")
    except Exception as e:
        log.warning(f"record usage ledger failed task={task_id}: {e}")
    try:
        from src.domains.insight.public import record_llm_usage
        record_llm_usage(body.provider, body.model, body.input, body.output,
                         body.cache_read or body.cache)
    except Exception:
        pass
    return {"status": "ok"}


@router.post("/tasks/{task_id}/complete")
def runtime_task_complete(task_id: str, body: CompleteBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    if not body.run_token:
        pass
    else:
        _guard = service.validate_run_token(task, body.run_token)
        if _guard == "stale":
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": "stale report (run_token mismatch), task likely requeued or rerun"})
    _usage = {"session_id": body.session_id, "work_dir": body.work_dir, "engine": body.engine,
              "write_denied": bool(body.write_denied)}
    service.set_task_signal(task_id, "stream_ended")
    service.finalize_by_stream_end(task_id, body.result_text or "", body.exit_code,
                                   usage=_usage, task_errors=body.task_errors)
    resp = {"status": "completed"}
    if body.exit_code:
        diag = _task_env_injection_diagnostic(task_id, credential_id)
        if diag:
            resp["env_audit"] = diag
    return resp


@router.post("/tasks/{task_id}/fail")
def runtime_task_fail(task_id: str, body: FailBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    if body.run_token:
        _guard = service.validate_run_token(task, body.run_token)
        if _guard == "stale":
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": "stale report (run_token mismatch), task likely requeued or rerun"})
    else:
        if str(task.get("status") or "").strip().lower() == "running":
            _fail_owned, _fail_why = service.task_owned_by_credential(task_id, credential_id)
            if not _fail_owned:
                log.warning(f"fail rejected: task={task_id} running on another engine "
                            f"credential_id={credential_id} reason={_fail_why}")
                raise HTTPException(status_code=409,
                                    detail={"code": "task_superseded",
                                            "message": f"fail rejected for a task running on "
                                                       f"another engine ({_fail_why})"})
    service.fail_task(task_id, body.error or body.failure_reason or "unknown error",
                      exit_code=body.exit_code, error_code=body.error_code,
                      task_errors=body.task_errors)
    resp = {"status": "failed"}
    diag = _task_env_injection_diagnostic(task_id, credential_id)
    if diag:
        resp["env_audit"] = diag
    return resp


@router.post("/tasks/{task_id}/requeue")
def runtime_task_requeue(task_id: str, body: RequeueBody = RequeueBody(),
                         credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    ok = service.requeue_task(task_id, force=bool(body.force),
                              expect_started_at=body.run_token or None,
                              queue_wait=str(body.queue_wait or ""),
                              session_conflict=bool(body.session_conflict))
    return {"status": "requeued", "recycled": ok}


def _owned_active_task_ids(c, runtime_id: int, task_ids) -> set:
    _ids = [str(x) for x in (task_ids or []) if x]
    if not _ids:
        return set()
    _ph = ",".join("?" * len(_ids))
    c.execute(f"SELECT id FROM agent_tasks WHERE runtime_id=? AND id IN ({_ph})",
              (int(runtime_id), *_ids))
    return {str(r[0]) for r in (c.fetchall() or [])}


@router.post("/runtimes/{runtime_id}/recover-orphans")
@audited
def runtime_recover_orphans(runtime_id: int, body: RecoverOrphansBody | None = None,
                            credential_id: int = Depends(_require_credential)):
    from src.domains.runtime.engine.task_activity import (RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS,
                                       has_recent_activity)
    RECOVER_ACTIVITY_WINDOW = RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS
    RECOVER_MAX_ATTEMPTS = int(os.environ.get("RECOVER_MAX_ATTEMPTS", "3"))
    RECOVER_GRACE_SECONDS = int(os.environ.get("RECOVER_GRACE_SECONDS", "300"))
    _now = datetime.now(timezone.utc)
    _active_cutoff = (_now - timedelta(seconds=RECOVER_ACTIVITY_WINDOW)).isoformat()
    _grace_cutoff_dt = _now - timedelta(seconds=RECOVER_GRACE_SECONDS)
    _active_whitelist_raw = set((body.active_task_ids if body else []) or [])
    from src.domains.runtime.agents.failure_info import (
        ENGINE_START_FAILURE_ERROR_TYPE, claim_no_session_fail_seconds,
        engine_session_never_started, engine_start_failure_text,
        session_start_failure_status)
    CLAIM_NO_SESSION_FAIL_SECONDS = claim_no_session_fail_seconds()
    RECENT_MESSAGE_ACTIVE_SECONDS = int(os.environ.get("RUNTIME_RECENT_MESSAGE_ACTIVE_SECONDS", "180"))
    from src.domains.runtime.engine.no_session_redispatch import (
        CLAIMED_TASK_STATUS_SQL, NoSessionFailureRecordError,
        handle_no_session_eviction)
    recovered, skipped_active, force_failed, skipped_young = [], [], [], []
    _fail_reason_by_tid: dict[str, str] = {}
    _fail_error_type_by_tid: dict[str, str] = {}
    skipped_active_reason = {}
    _require_runtime_owned(runtime_id, credential_id)
    with db_lock:
        c = db.cursor()
        _active_whitelist = _owned_active_task_ids(c, runtime_id, _active_whitelist_raw)
        from src.domains.runtime.engine.recovery_budget import (
            has_recovery_budget, recovery_select_expr, table_columns)
        _orphan_cols = table_columns(c)
        _has_recovery = has_recovery_budget(_orphan_cols)
        _recovery_expr = recovery_select_expr(_orphan_cols, "t")
        c.execute(
            "SELECT t.id, t.attempts, t.runtime_id, t.event_seq, t.started_at, t.created_at, "
            "COALESCE(t.runtime_session_id,''), "
            "(SELECT MAX(m.created_at) FROM task_messages m WHERE m.task_id=t.id), "
            "COALESCE(t.pool_tag,''), COALESCE(t.pool_agent_type,''), "
            f"COALESCE(t.agent_type,''), {_recovery_expr}, COALESCE(t.errors,'') "
            f"FROM agent_tasks t WHERE t.runtime_id=? "
            f"AND t.status IN ({CLAIMED_TASK_STATUS_SQL})",
            (runtime_id,))
        rows = c.fetchall()
        _seq_by_tid = {}
        for tid, attempts, rid, ev_seq, _sa, _ca, _rs, _lm, _pt, _pat, _at, _rec, _errs in rows:
            _seq_by_tid[tid] = ev_seq
        for (tid, attempts, rid, _ev_seq, started_at, created_at, _rsid, _last_msg,
             _pool_tag, _pool_type, _agent_type, _recovery, _raw_errors) in rows:
            if tid in _active_whitelist:
                skipped_active.append(tid)
                skipped_active_reason[tid] = "active_whitelist"
                continue
            _lm_ts = parse_dt(_last_msg) if _last_msg else None
            if _lm_ts is not None and (_now.timestamp() - _lm_ts) <= RECENT_MESSAGE_ACTIVE_SECONDS:
                skipped_active.append(tid)
                skipped_active_reason[tid] = "recent_message"
                continue
            _age_base = started_at or created_at
            _age_seconds = None
            if _age_base:
                try:
                    _age_dt0 = datetime.fromisoformat(_age_base)
                    if _age_dt0.tzinfo is None:
                        _age_dt0 = _age_dt0.replace(tzinfo=timezone.utc)
                    _age_seconds = (_now - _age_dt0).total_seconds()
                except Exception:
                    _age_seconds = None
            _session_status = session_start_failure_status(
                _raw_errors, started_at=started_at)
            _aged_no_session = (
                engine_session_never_started(
                    _rsid, _last_msg, _raw_errors, started_at)
                and _age_seconds is not None
                and _age_seconds >= CLAIM_NO_SESSION_FAIL_SECONDS)
            if _session_status or _aged_no_session:
                _detail = (
                    f"task {tid} worker reported {_session_status}"
                    if _session_status else
                    f"task {tid} no engine session for "
                    f">{CLAIM_NO_SESSION_FAIL_SECONDS}s")
                try:
                    _outcome = handle_no_session_eviction(
                        c, tid, rid, _seq_by_tid.get(tid), _raw_errors,
                        started_at=started_at, attempt=attempts or 0,
                        detail=_detail)
                except NoSessionFailureRecordError as _nfe:
                    log.warning(
                        f"recover-orphans: record no-session failure task "
                        f"{tid} failed: {_nfe}")
                    try:
                        c.connection.rollback()
                    except Exception as _rbe:
                        log.warning(
                            f"recover-orphans: rollback failed: {_rbe}")
                    return {
                        "message": "orphans recovery aborted: no-session "
                                   "failure record failed",
                        "recovered": [], "skipped_active": [],
                        "skipped_active_reason": {}, "skipped_young": [],
                        "force_failed": [],
                        "error": "no_session_record_failed",
                    }
                if _outcome.get("evict"):
                    if _outcome.get("redispatched"):
                        recovered.append(tid)
                    continue
                if _aged_no_session:
                    _fail_txt = engine_start_failure_text(
                        _age_seconds, CLAIM_NO_SESSION_FAIL_SECONDS)
                    _upd = c.execute(
                        "UPDATE agent_tasks SET status='failed', attempts=?, "
                        "result_text=?, completed_at=? WHERE id=? "
                        "AND status IN ('dispatched','running') AND COALESCE(started_at,'')=?",
                        ((attempts or 0) + 1, _fail_txt, _now.isoformat(), tid,
                         started_at or ""))
                    if not (getattr(_upd, "rowcount", 0) or 0):
                        continue
                    if rid and rid > 0:
                        from src.domains.runtime.engine.service import release_busy_slot
                        release_busy_slot(rid, cursor=c)
                    force_failed.append(tid)
                    _fail_reason_by_tid[tid] = _fail_txt
                    _fail_error_type_by_tid[tid] = ENGINE_START_FAILURE_ERROR_TYPE
                    continue
            if _age_seconds is not None:
                try:
                    _age_dt = datetime.fromisoformat(_age_base)
                    if _age_dt.tzinfo is None:
                        _age_dt = _age_dt.replace(tzinfo=timezone.utc)
                    if _age_dt > _grace_cutoff_dt:
                        skipped_young.append(tid)
                        continue
                except Exception:
                    pass
            try:
                c.execute(
                    "SELECT 1 FROM task_messages WHERE task_id=? AND created_at > ? LIMIT 1",
                    (tid, _active_cutoff))
                if c.fetchone():
                    skipped_active.append(tid)
                    skipped_active_reason[tid] = "recent_activity"
                    continue
            except Exception:
                pass
            _att = (attempts or 0) + 1
            _pool_fill = ""
            try:
                c.execute("SELECT agent_type FROM agent_tasks WHERE id=?", (tid,))
                _pr = c.fetchone()
                if _pr and _pr[0]:
                    _pool_fill = _pr[0]
            except Exception:
                pass
            c.execute(
                "UPDATE agent_tasks SET attempts=?, "
                "status=CASE WHEN ? >= ? THEN 'failed' ELSE 'queued' END, "
                "started_at=CASE WHEN ? >= ? THEN started_at ELSE NULL END, "
                "result_text=CASE WHEN ? >= ? "
                "THEN 'recover-orphans attempts cap reached (possible self-restart loop)' "
                "ELSE result_text END, "
                "runtime_id=CASE WHEN ? >= ? THEN runtime_id ELSE 0 END, "
                "pool_tag=CASE WHEN ? < ? AND pool_tag='' "
                "THEN ? ELSE pool_tag END, "
                "pool_agent_type=CASE WHEN ? < ? AND pool_agent_type='' "
                "THEN ? ELSE pool_agent_type END "
                "WHERE id=?",
                (_att,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS, _pool_fill,
                 _att, RECOVER_MAX_ATTEMPTS, _pool_fill, tid))
            if _att >= RECOVER_MAX_ATTEMPTS:
                force_failed.append(tid)
                _fail_reason_by_tid[tid] = (
                    "recover-orphans attempts cap reached (possible self-restart loop)")
            else:
                recovered.append(tid)
            if rid and rid > 0:
                from src.domains.runtime.engine.service import release_busy_slot
                release_busy_slot(rid, cursor=c)
        db.commit()
    for _tid in recovered:
        try:
            from src.domains.runtime.engine.service import sync_task_session_token
            _new_tk = sync_task_session_token(_tid, force=True)
            if not _new_tk:
                log.warning(f"recover-orphans: token reissue returned empty for task {_tid}")
        except Exception as _tke:
            log.warning(f"recover-orphans: token reissue failed for task {_tid}: {_tke}")
    for tid in force_failed:
        _seq = _seq_by_tid.get(tid)
        if not _seq:
            continue
        try:
            from src.domains.runtime.event_store import update_event_complete
            from src.domains.runtime.agents.failure_info import build_failure_info
            _reason = _fail_reason_by_tid.get(tid) or (
                "recover-orphans attempts cap reached (possible self-restart loop)")
            update_event_complete(
                _seq, "failed", exit_code=1,
                completed_at=datetime.now(timezone.utc).isoformat(),
                result=f"{_reason}, 任务判死",
                failure_info=build_failure_info(
                    error_type=_fail_error_type_by_tid.get(tid, "AttemptsExhausted"),
                    phase="recover",
                    message=_reason, exit_code=1))
        except Exception as e:
            log.warning(f"recover-orphans event writeback failed tid={tid}: {e}")
    if recovered or skipped_active or force_failed or skipped_young:
        log.info(f"recover-orphans runtime={runtime_id}: recovered={recovered} "
                 f"skipped_active={skipped_active} skipped_active_reason={skipped_active_reason} "
                 f"skipped_young={skipped_young} force_failed={force_failed}")
    return {"message": "orphans recovered", "recovered": recovered,
            "skipped_active": skipped_active, "skipped_active_reason": skipped_active_reason,
            "skipped_young": skipped_young, "force_failed": force_failed}



@router.get("/tasks/{task_id}/status", operation_id="runtime_task_status", summary="Task status polling", description="Task status polling (chat front-end D5 typewriter fallback). Issue #539: also the authorized query path referenced by pipeline segment output.task_ref.query_path — returns full result_text for authorized callers; pipeline summaries only carry a redacted result_ref summary.")
def get_task_status(task_id: str, user: dict = Depends(require_no_session_token)):
    ensure_task_user_access(task_id, user)
    task = service.get_task_status_view(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    return task

def _cwd_or_derived(cwd: str, repo_key: str, agent_type: str, issue_id: str, task_id: str,
                    pr_number: str = "") -> str:
    if cwd or not repo_key or not agent_type:
        return cwd
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        return get_agent_workdir(repo_key, agent_type, issue_id or "", pr_number)
    except Exception as e:
        log.warning(f"cwd fallback failed (task={task_id}): {e}")
        return cwd


def _takeover_context_not_found(issue_number: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"code": 404, "message": f"没有找到 Issue #{issue_number} 正在运行的任务"},
    )


@router.get("/issues/takeover-context", operation_id="runtime_takeover_context", summary="Takeover context for an issue", description="Returns the running task's full context (prompt, env_extra, messages) for interactive takeover in dsh-web.")
def takeover_context(repo_key: str = Query(..., description="Repository key (e.g. gitcode:owner/repo)"),
                     issue_number: str = Query(..., description="Issue number (without #)"),
                     user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    issue_number = issue_number.lstrip("#")
    _issue_id = f"#{issue_number}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, agent_type, skill, prompt, env_extra, cwd, runtime_id, repo_key, issue_id "
            "FROM agent_tasks "
            "WHERE repo_key=? AND issue_id=? AND status IN ('running','dispatched') "
            "ORDER BY created_at DESC LIMIT 1",
            (repo_key, _issue_id))
        row = c.fetchone()
    if not row:
        raise _takeover_context_not_found(issue_number)
    task_id, status, agent_type, skill, prompt, env_extra, cwd, runtime_id, task_repo_key, task_issue_id = row
    try:
        ensure_task_user_access(task_id, user)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise _takeover_context_not_found(issue_number) from None
        raise
    messages = service.list_task_messages_recent(task_id, limit=200)
    env_extra_error = ""
    try:
        from src.domains.runtime.engine.env_extra_security import (
            decrypt_env_extra_with_status, redact_env_extra,
        )
        _cred_id = service.runtime_credential_id(runtime_id)
        _env_ctx, env_extra_error = decrypt_env_extra_with_status(
            env_extra, task_id=task_id, credential_id=_cred_id)
        _env_ctx = redact_env_extra(_env_ctx if isinstance(_env_ctx, dict) else {})
        env_extra = json.dumps(_env_ctx if isinstance(_env_ctx, dict) else {},
                               ensure_ascii=False)
    except Exception as _env_e:
        log.warning(f"takeover_context: env_extra 解密失败，返回空对象 task={task_id}: {_env_e}")
        env_extra = "{}"
    return {
        "task_id": task_id,
        "status": status,
        "agent_type": agent_type or "",
        "skill": skill or "",
        "prompt": prompt or "",
        "env_extra": env_extra or "{}",
        "env_extra_error": env_extra_error,
        "cwd": cwd or "",
        "runtime_id": runtime_id or 0,
        "repo_key": task_repo_key or "",
        "issue_id": task_issue_id or "",
        "messages": messages,
    }


@router.get("/tasks/{task_id}/detail", operation_id="runtime_task_detail", summary="Task detail (takeover)", description="Returns full task fields for interactive takeover: prompt, env_extra, skill, cwd, etc.")
def get_task_detail(task_id: str, user: dict = Depends(require_no_session_token_or_admin)):
    ensure_task_user_access(task_id, user)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="not found")
    from src.domains.runtime.engine.env_extra_security import redact_env_extra
    _raw_env = task.get("env_extra") or {}
    _env_extra = redact_env_extra(_raw_env)
    # 派发期声明注入审计（仅变量名/状态，无值）随快照返回，
    # 任务卡片据此展示「缺失变量」，而不是等任务执行途中报错。
    from src.domains.runtime.pipeline.dispatch_env_declaration import (
        parse_dispatch_env_audit,
    )
    _dispatch_audit = parse_dispatch_env_audit(_raw_env)
    from src.kernel.pr_scope import pr_number_from_env_extra
    _pr_cwd = pr_number_from_env_extra(task.get("env_extra"))
    _cwd = _cwd_or_derived(task.get("cwd") or "", task.get("repo_key") or "",
                           task.get("agent_type") or "", task.get("issue_id") or "", task_id,
                           _pr_cwd)
    from src.kernel.issue_ident import event_seq_domain_fields
    return {
        "id": task["id"],
        "status": task["status"],
        "agent_type": task.get("agent_type") or "",
        "skill": task.get("skill") or "",
        "prompt": task.get("prompt") or "",
        "env_extra": _env_extra,
        "env_extra_error": task.get("env_extra_error") or "",
        "dispatch_env_missing": _dispatch_audit.get("missing") or [],
        "cwd": _cwd,
        "repo_key": task.get("repo_key") or "",
        "issue_id": task.get("issue_id") or "",
        "runtime_id": task.get("runtime_id") or 0,
        "event_seq": task.get("event_seq") or 0,
        **event_seq_domain_fields(task.get("event_seq")),
        "server_url": task.get("server_url") or "",
    }


@router.get("/tasks/{task_id}/state")
def runtime_task_state(task_id: str, credential_id: int = Depends(_require_credential)):
    task = service.get_task(task_id)
    if not task:
        return {"status": "not_found"}
    ensure_task_access(task_id, credential_id)
    return {"status": task.get("status") or ""}


def _authorize_task_write(task: dict, user: dict, capability: str = "repo.task.cancel") -> None:
    if _is_platform_admin_user(user):
        return
    task = task or {}
    repo_key = str(task.get("repo_key") or "").strip()
    if repo_key:
        from src.domains.mgmt import public as _mgmt_pub
        _mgmt_pub.check_repo_write_access(user, repo_key, capability)
        if (str(user.get("auth_type") or "") != "session_token"
                and _mgmt_pub.authz_mode() != "enforce"):
            uid = str(user.get("id") or "")
            if not _mgmt_pub.has_user_repo_relation(uid, repo_key):
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "PERMISSION_DENIED",
                    "message": "无权操作该仓库的任务"})
        return
    from src.domains.runtime import task_access as _task_access
    task_id = str(task.get("id") or task.get("task_id") or "").strip()
    if not task_id:
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "error_code": "PERMISSION_DENIED",
                                                     "message": "无权操作该任务"})
    _task_access.ensure_task_user_access(task_id, user)


@router.post("/tasks/{task_id}/cancel", operation_id="runtime_task_cancel", summary="Cancel task", description="Cancels a task (status=cancelled); the worker exits on the next heartbeat.")
@audited
def cancel_task(task_id: str, user: dict = Depends(require_no_session_token)):
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    _authorize_task_write(task, user, "repo.task.cancel")
    service.cancel_task(task_id)
    if (task.get("event_type") or "") == "autopilot_event" and task.get("event_seq"):
        try:
            from src.domains.runtime.engine.scheduler import _update_execution_result
            _update_execution_result(int(task["event_seq"]), "cancelled", error="用户手动终止")
        except Exception as e:
            log.warning(f"Cancel: autopilot exec sync failed (task={task_id}, event_seq={task.get('event_seq')}): {e}")
    return {"message": f"任务 {task_id} 已取消", "status": "cancelled"}


@router.post("/tasks/{task_id}/converge-event", operation_id="runtime_task_converge_event",
             summary="Converge event state to task terminal state",
             description="Issue #587 compensation entry: task already terminal (completed/failed/cancelled) "
                         "but associated event stuck running/pending (report lost). Converges event to the "
                         "task's terminal status. Idempotent; safe to call repeatedly.")
@audited
def converge_event(task_id: str, user: dict = Depends(require_no_session_token)):
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    _authorize_task_write(task, user, "repo.task.cancel")
    _res = service.converge_event_to_task(task_id)
    log.info(f"converge-event: task={task_id} by={user.get('username', '')} result={_res.get('status')}")
    if task.get("event_seq"):
        try:
            from src.domains.runtime.routes.events import _audit_admin_action
            _audit_admin_action(task.get("repo_key", "") or "", int(task["event_seq"]),
                                "converge-event", user, task_id=task_id)
        except Exception as _ae:
            log.warning(f"converge-event: audit failed for task={task_id}: {_ae}")
    return _res


def _terminal_task_ids_by_event_engine(cursor, rids, status: str = "") -> set:
    from src.kernel.task_states import TERMINAL_TASK_STATUSES

    rid_set = {int(r) for r in (rids or []) if r}
    if not rid_set:
        return set()
    term_ph = ",".join("?" for _ in TERMINAL_TASK_STATUSES)
    sql = ("SELECT id, event_seq FROM agent_tasks "
           "WHERE COALESCE(runtime_id,0)=0 AND event_seq>0 "
           f"AND status IN ({term_ph})")
    params: list = list(TERMINAL_TASK_STATUSES)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(_FALLBACK_TASK_SCAN_LIMIT)
    try:
        rows = cursor.execute(sql, params).fetchall()
    except Exception as e:
        log.warning(f"issue4846 attribution fallback task scan failed: {e}")
        return set()
    if not rows:
        return set()
    seqs = sorted({int(r[1]) for r in rows if r[1]})
    if not seqs:
        return set()
    ph = ",".join("?" for _ in seqs)
    try:
        ev_rows = cursor.execute(
            f"SELECT seq, runtime FROM events WHERE seq IN ({ph})", seqs).fetchall()
    except Exception as e:
        log.warning(f"issue4846 attribution fallback event scan failed: {e}")
        return set()
    name_by_seq = {int(r[0]): (r[1] or "").strip() for r in ev_rows if r[1]}
    if not name_by_seq:
        return set()
    from src.domains.runtime.engine.instances import resolve_instance_id
    rid_by_name: dict[str, int] = {}
    out: set = set()
    for tid, seq in rows:
        _name = name_by_seq.get(int(seq or 0), "")
        if not _name:
            continue
        if _name not in rid_by_name:
            try:
                rid_by_name[_name] = int(resolve_instance_id(_name) or 0)
            except Exception:
                rid_by_name[_name] = 0
        if rid_by_name[_name] in rid_set:
            out.add(tid)
    return out


def _runtime_scope_visible(runtime_row, vis: dict) -> bool:
    if not runtime_row:
        return bool(vis.get("admin"))
    return engine_visible(runtime_row[0], runtime_row[1], vis)


def _task_skill_metadata(skill, event_type) -> dict:
    return {"skill_bound": bool((skill or "").strip()),
            "event_type": (event_type or "").strip()}


@router.get("/runtimes/{runtime_id}/tasks", operation_id="runtime_tasks_list", summary="List runtime tasks", description="Tasks of a device (front-end device view). Issue #6770: a worker session (tk_) may read the whole-device view of the runtime its own task runs on; other devices stay denied. Issue #6831: the response carries `total`/`has_more` alongside `limit`/`offset`, so callers can page the full task set instead of guessing from a silently truncated view; `total` counts the matching rows before the per-row visibility filter and `filtered_out` reports how many rows the current page dropped, so page the raw set by advancing `offset` by `limit` (not by `len(tasks)`). Issue #8137: every row also carries `skill_bound` (bool) and `event_type` (the task type / domain that produced the task, e.g. `autopilot_event`, `a2a_event`). The stored `skill` column is `\"\"` when a task runs without a skill: `skill_bound=false` together with a non-empty `event_type` is a skill-less automation task, while an empty `event_type` means the task record carries no task-type metadata, so callers can tell the two apart instead of reading every empty `skill` as missing evidence.")
def list_runtime_tasks(runtime_id: int, user: dict = Depends(require_runtime_read),
                             status: str = "",
                             limit: int = Query(50, ge=1, le=500, description="最多返回条数，1-500"),
                             offset: Annotated[int, Query(ge=0, description="原始行集合的偏移（Issue #6831）；按 limit 步进，不要按本页 visible 行数步进，否则 filtered_out>0 时会漏行")] = 0,
                             repo: str = ""):
    worker_device_view = ensure_session_runtime_read(user, runtime_id)
    clauses: list = []
    params: list = []
    vis = load_user_visibility(user)
    with _domain_cursor("runtime") as c:
        c.execute("SELECT credential_id, host_name FROM agent_runtimes WHERE id=?",
                  (runtime_id,))
        scope_visible = _runtime_scope_visible(c.fetchone(), vis)
        fallback_ids = _terminal_task_ids_by_event_engine(c, [runtime_id], status)
        if fallback_ids:
            clauses.append(f"(t.runtime_id=? OR t.id IN ({','.join('?' * len(fallback_ids))}))")
            params.extend([runtime_id] + sorted(fallback_ids))
        else:
            clauses.append("t.runtime_id=?")
            params.append(runtime_id)
        if status:
            clauses.append("t.status=?")
            params.append(status)
        if repo:
            _base = repo.split(":", 1)[1] if ":" in repo else repo
            repo_key = f"gitcode:{_base}"
            _rk_list = [f"gitcode:{_base}", f"github:{_base}"]
            clauses.append(f"t.repo_key IN ({','.join('?' * len(_rk_list))})")
            params.extend(_rk_list)
        _where_sql = " AND ".join(clauses)
        c.execute(
            "SELECT COUNT(*) FROM agent_tasks t "
            "LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            f"WHERE {_where_sql}",
            params)
        _cnt = c.fetchone()
        total = int(_cnt[0] or 0) if _cnt else 0
        c.execute(
            "SELECT t.id, t.repo_key, t.agent_type, t.skill, t.status, t.exit_code, "
            "t.result_text, t.created_at, t.started_at, t.completed_at, t.issue_id, "
            "t.event_seq, t.user_id, t.account, r.credential_id, r.host_name, r.id, "
            "t.event_type "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            f"WHERE {_where_sql} ORDER BY t.created_at DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        _rows = c.fetchall()
        from src.kernel.issue_ident import event_seq_domain_fields
        tasks = []
        filtered_out = 0
        for r in _rows:
            if (not worker_device_view and not scope_visible
                    and not task_visible({
                        "user_id": r[12], "account": r[13], "repo_key": r[1],
                        "has_runtime": r[16] is not None,
                        "runtime_credential_id": r[14], "host_name": r[15],
                    }, vis)):
                filtered_out += 1
                continue
            tasks.append(
                {"id": r[0], "repo_key": r[1], "agent_type": r[2], "skill": r[3],
                 **_task_skill_metadata(r[3], r[17]),
                 "status": r[4], "exit_code": r[5], "result_text": (r[6] or "")[:200],
                 "created_at": normalize_event_time(r[7]), "started_at": normalize_event_time(r[8]),
                 "completed_at": normalize_event_time(r[9]),
                 "issue_id": r[10] or "", "event_seq": r[11] or 0,
                 **event_seq_domain_fields(r[11])})
        return {"tasks": tasks, "total": total, "has_more": offset + len(_rows) < total,
                "limit": limit, "offset": offset, "filtered_out": filtered_out}


@router.get("/runtimes/{runtime_id}/sessions", operation_id="runtime_sessions_list", summary="List runtime sessions", description="Engine sessions filtered by agent_tasks.runtime_id; only sessions with matching tasks are returned.")
def list_runtime_sessions(runtime_id: int, user: dict = Depends(require_runtime_visible),
                                repo: str = ""):
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt import public as _mgmt_pub

    repo_clause = ""
    params: list = []
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        _rk_list = [f"gitcode:{_base}", f"github:{_base}"]
        repo_clause = f" AND repo_key IN ({','.join('?' * len(_rk_list))})"
        params.extend(_rk_list)

    vis = load_user_visibility(user)
    _is_admin = bool(vis.get("admin"))
    _uid = str((user or {}).get("id") or "")

    with _domain_cursor("runtime") as c:
        c.execute(
            f"SELECT id, agent_type, repo_key, status, skill, created_at, last_active_at, "
            f"runtime_session_id "
            f"FROM devops_agent_session WHERE 1=1{repo_clause} ORDER BY last_active_at DESC",
            params
        )
        sessions = []
        session_rows = c.fetchall()
        _visible_repos: set[str] = set()
        if not _is_admin and _uid:
            _session_repo_keys = {str(r[2] or "") for r in session_rows if r[2]}
            if _session_repo_keys:
                _visible_repos = _mgmt_pub.readable_repo_key_subset(
                    _uid, _session_repo_keys)
        for r in session_rows:
            sid = r[0]
            agent_type = r[1] or ""
            repo_key_raw = r[2] or ""
            if not _is_admin and repo_key_raw and _uid:
                if repo_key_raw not in _visible_repos:
                    continue
            c.execute(
                "SELECT id, issue_id, event_seq, agent_type, status, exit_code, created_at, started_at "
                "FROM agent_tasks WHERE agent_session_id=? AND runtime_id=? "
                "AND status IN ('running','queued','dispatched') ORDER BY created_at DESC LIMIT 1",
                (sid, runtime_id)
            )
            current = None
            cr = c.fetchone()
            if cr:
                current = {
                    "id": cr[0], "issue_id": cr[1] or "", "event_seq": cr[2] or 0,
                    "agent_type": cr[3] or "", "status": cr[4] or "",
                    "created_at": normalize_event_time(cr[5]),
                    "started_at": normalize_event_time(cr[6]),
                }
            c.execute(
                "SELECT id, issue_id, event_seq, agent_type, status, exit_code, created_at, started_at, completed_at "
                "FROM agent_tasks WHERE agent_session_id=? AND runtime_id=? "
                "AND status IN ('completed','failed','cancelled') ORDER BY event_seq DESC LIMIT 20",
                (sid, runtime_id)
            )
            tasks = []
            for tr in c.fetchall():
                tasks.append({
                    "id": tr[0], "issue_id": tr[1] or "", "event_seq": tr[2] or 0,
                    "agent_type": tr[3] or "", "status": tr[4] or "",
                    "exit_code": tr[5], "created_at": normalize_event_time(tr[6]),
                    "started_at": normalize_event_time(tr[7]),
                    "completed_at": normalize_event_time(tr[8]),
                })
            if not current and not tasks:
                continue
            sessions.append({
                "id": sid,
                "agent_type": agent_type,
                "repo_key": repo_key_raw.split(":", 1)[1] if ":" in repo_key_raw else repo_key_raw,
                "status": "running" if current else "idle",
                "skill": r[4] or "",
                "created_at": normalize_event_time(r[5]),
                "last_active_at": normalize_event_time(r[6]),
                "runtime_session_id": r[7] or "",
                "current_task": current,
                "tasks": tasks,
            })
        return {"sessions": sessions, "total": len(sessions)}


@router.get("/credentials/{cid}/tasks", operation_id="runtime_credential_tasks", summary="Tasks aggregated by credential", description="Tasks aggregated by credential across all its engine instances. Issue #8137: rows carry the same `skill_bound`/`event_type` fields as the runtime task list — an empty `skill` with `skill_bound=false` and a non-empty `event_type` is a skill-less automation task, an empty `event_type` means the task record carries no task-type metadata.")
def list_credential_tasks(cid: int, user: dict = Depends(require_no_session_token),
                                status: str = "", limit: int = 50):
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine.instances import engine_mounts_to_credential
    with _domain_cursor("runtime") as c:
        c.execute("SELECT id FROM agent_runtimes WHERE credential_id=?", (cid,))
        rid_rows = c.fetchall()
        c.execute("SELECT device_name FROM runtime_credentials WHERE id=?", (cid,))
        dev_row = c.fetchone()
    rids = [r[0] for r in rid_rows]
    dev_name = (dev_row[0] or "") if dev_row else ""
    if (dev_name or "").strip():
        with _domain_cursor("runtime") as c:
            c.execute("SELECT id, host_name FROM agent_runtimes WHERE credential_id=0")
            local_rows = c.fetchall()
        rids.extend(rid for rid, hn in local_rows
                    if engine_mounts_to_credential(0, hn, dev_name))
    if not rids:
        return {"tasks": []}
    ph = ",".join("?" for _ in rids)
    vis = load_user_visibility(user)
    scope_visible = bool(vis.get("admin")) or cid in vis["credential_ids"]
    with _domain_cursor("runtime") as c:
        fallback_ids = _terminal_task_ids_by_event_engine(c, rids, status)
        if fallback_ids:
            clauses = [f"(t.runtime_id IN ({ph}) OR t.id IN ({','.join('?' * len(fallback_ids))}))"]
            params = list(rids) + sorted(fallback_ids)
        else:
            clauses = [f"t.runtime_id IN ({ph})"]
            params = list(rids)
        if status:
            clauses.append("t.status=?")
            params.append(status)
        params.append(limit)
        c.execute(
            "SELECT t.id, t.repo_key, t.agent_type, t.skill, t.status, t.exit_code, "
            "t.result_text, t.created_at, t.started_at, t.completed_at, "
            "t.user_id, t.account, r.credential_id, r.host_name, r.id, t.event_type "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC LIMIT ?",
            params)
        tasks = []
        for r in c.fetchall():
            if not scope_visible and not task_visible({
                "user_id": r[10], "account": r[11], "repo_key": r[1],
                "has_runtime": r[14] is not None,
                "runtime_credential_id": r[12], "host_name": r[13],
            }, vis):
                continue
            tasks.append(
                {"id": r[0], "repo_key": r[1], "agent_type": r[2], "skill": r[3],
                 **_task_skill_metadata(r[3], r[15]),
                 "status": r[4], "exit_code": r[5], "result_text": (r[6] or "")[:200],
                 "created_at": normalize_event_time(r[7]), "started_at": normalize_event_time(r[8]),
                 "completed_at": normalize_event_time(r[9])})
        return {"tasks": tasks}


@router.get("/credentials/{cid}/worker-instances", operation_id="runtime_credential_worker_instances", summary="Active worker instances by credential", description="Worker instances currently holding a lease under one credential (Issue #6759). Operators and dispatch read which hosts/workdirs/pids share the credential, so a same-credential identity conflict is visible without scanning Worker or server logs.")
def list_credential_worker_instances(cid: int, user: dict = Depends(require_no_session_token)):
    vis = load_user_visibility(user)
    if not (bool(vis.get("admin")) or cid in vis["credential_ids"]):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "credential not visible to caller"})
    from src.domains.runtime.engine import worker_instances as _winst
    with _domain_cursor("runtime") as c:
        c.execute("SELECT credential_uid, name FROM runtime_credentials WHERE id=?", (cid,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404,
                                detail={"code": 404, "message": "credential not found"})
        cred_uid = (row[0] or "").strip()
        cred_name = row[1] or ""
        instances = _winst.active_instances(c, cred_uid) if cred_uid else []
    return {
        "credential_id": cid,
        "credential_uid": cred_uid,
        "credential_name": cred_name,
        "count": len(instances),
        "active_instances": instances,
    }


def _server_url() -> str:
    try:
        from src.domains.mgmt.public import get_worker_connect_url
        return get_worker_connect_url()
    except Exception:
        return ""


@router.get("/install-pull")
def runtime_install_pull_script():
    from pathlib import Path
    from fastapi.responses import PlainTextResponse
    script_path = str(Path(__file__).resolve().parents[4] / "scripts" / "install-pull.sh")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "install script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read install script failed"})
    try:
        from src.domains.mgmt.public import get_server_base_url
        base = (get_server_base_url() or "").strip()
    except Exception:
        base = ""
    if base:
        content = content.replace('SERVER="https://grape.example.com"', f'SERVER="{base}"')
    return PlainTextResponse(content, media_type="text/plain")


@router.get("/install")
def runtime_install_script():
    from fastapi.responses import PlainTextResponse
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                               "scripts", "install-worker.sh")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "install script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read install script failed"})
    _base = _server_url()
    if _base:
        content = content.replace('SERVER="https://grape.example.com"', f'SERVER="{_base}"')
    return PlainTextResponse(content, media_type="text/plain")


@router.get("/install.ps1")
def runtime_install_script_ps1():
    from fastapi.responses import PlainTextResponse
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                               "scripts", "install-worker.ps1")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "install script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read install script failed"})
    _base = _server_url()
    if _base:
        content = content.replace('$Server = "https://grape.example.com"', f'$Server = "{_base}"')
    return PlainTextResponse(content, media_type="text/plain; charset=utf-8")


@router.get("/start-worker.ps1")
def runtime_start_worker_script_ps1():
    from fastapi.responses import PlainTextResponse
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                               "scripts", "start-worker.ps1")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "start-worker script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read start-worker script failed"})
    body = b"\xef\xbb\xbf" + content.encode("utf-8")
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8")


@router.get("/install/latest")
def runtime_install_latest(credential_id: int = Depends(_require_credential)):
    from src.kernel.worker_package import published_worker_version, worker_code_version
    return {"version": published_worker_version(), "code_version": worker_code_version()}


def _package_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _log_worker_package(route: str, pkg: str, *, phase: str) -> None:
    try:
        size = os.path.getsize(pkg)
    except OSError:
        size = -1
    if phase == "start":
        log.info("worker package download start route=%s", route)
        return
    if phase == "package":
        try:
            from src.kernel.worker_package import package_version

            ver = package_version()
        except Exception:
            ver = ""
        log.info("worker package download package route=%s file=%s bytes=%s version=%s sha256=%s",
                 route, os.path.basename(pkg), size, ver, _package_sha256(pkg))
        return
    log.info("worker package download end route=%s bytes=%s", route, size)


def _obs_package_source_enabled() -> bool:
    try:
        from src.domains.runtime.storage.worker_package_obs import is_obs_source
        return is_obs_source()
    except Exception:
        return False


def _obs_unavailable_503(message: str, reason: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": 503, "message": message, "reason": reason},
        headers={"Retry-After": "60"},
    )


def _serve_obs_worker_package(route: str):
    from src.domains.runtime.storage import worker_package_obs as wpo
    try:
        entry = wpo.get_current_release()
        cfg = wpo.load_config(role="runtime")
        client = wpo.make_client(cfg)
        url = wpo.signed_get_url(cfg, client, entry["key"])
    except wpo.WorkerPackageUnavailable as err:
        wpo.record_download(503, route=route, reason=err.reason)
        raise _obs_unavailable_503(err.message, err.reason)
    except wpo.WorkerPackageConfigError as err:
        wpo.record_download(503, route=route, reason=wpo.REASON_OBS_UNAVAILABLE)
        raise _obs_unavailable_503(str(err), wpo.REASON_OBS_UNAVAILABLE)
    if wpo.proxy_fallback_enabled():
        try:
            stream = wpo.open_object_stream(url)
        except wpo.WorkerPackageUnavailable as err:
            wpo.record_download(503, route=route, reason=err.reason)
            raise _obs_unavailable_503(err.message, err.reason)
        wpo.record_proxy_download(
            route=route, version=entry["version"], sha256=entry["sha256"],
            size=entry["size"], source=entry["source"])
        headers = {"Content-Disposition": 'attachment; filename="grape-worker.tar.gz"'}
        if entry["size"]:
            headers["Content-Length"] = str(entry["size"])

        def _iter_chunks():
            try:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        from fastapi.responses import StreamingResponse
        return StreamingResponse(_iter_chunks(), media_type="application/gzip",
                                 headers=headers)
    wpo.record_download(
        302, route=route, version=entry["version"],
        normalized_version=entry["normalized_version"], sha256=entry["sha256"],
        size=entry["size"], source=entry["source"], key=entry["key"])
    from fastapi.responses import RedirectResponse
    return RedirectResponse(
        url=url,
        status_code=302,
        headers={"Content-Disposition": 'attachment; filename="grape-worker.tar.gz"'},
    )


def _serve_cached_worker_package(*, nginx_redirect: bool):
    """只读下发缓存中的 worker 安装包（Issue #6923），不在请求内构建。

    - 缓存包存在：直接下发（失配时优先发上一版可用包，标记 stale 并登记后台
      单飞重建——可用性优先，重建在后台收敛）；
    - 无任何可用包（冷启动）：登记后台单飞构建后返回 503 + Retry-After，
      错误体按后台构建状态区分「构建中/上次构建失败」。
    """
    if _obs_package_source_enabled():
        return _serve_obs_worker_package("cached")
    from fastapi.responses import FileResponse, Response
    from src.kernel import worker_package as wp
    pkg = wp.PKG_PATH
    if not os.path.isfile(pkg):
        st = wp.background_build_status()
        wp.start_background_build()
        if st.get("state") == "failed":
            raise HTTPException(
                status_code=503,
                detail={"code": 503, "message": "worker package build failed, retry later",
                        "build_state": "failed", "build_error": st.get("error", "")},
                headers={"Retry-After": "30"},
            )
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "message": "worker package build in progress, retry later",
                    "build_state": "building"},
            headers={"Retry-After": "30"},
        )
    try:
        stale = wp.cache_stamp_stale()
    except Exception as _e:
        log.warning(f"worker_package: cache stamp check failed: {_e}")
        stale = False
    if stale:
        log.info(
            f"worker_package: serving stale cached package (stamp mismatch), "
            f"background rebuild scheduled: code={wp.worker_code_version()}")
        wp.start_background_build()
    if nginx_redirect and os.environ.get("GRAPE_WORKER_NGINX_REDIRECT", "").lower() in ("1", "true", "yes"):
        _nginx_path = pkg[1:] if pkg.startswith("/") else pkg
        return Response(
            headers={
                "Content-Type": "application/gzip",
                "Content-Disposition": 'attachment; filename="grape-worker.tar.gz"',
                "X-Accel-Redirect": f"/_internal/{_nginx_path}",
            },
            status_code=200,
        )
    return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")


@router.get("/grape-worker.tar.gz")
def runtime_worker_package_public():
    global _pkg_download_count
    with _pkg_download_lock:
        if _pkg_download_count >= _PKG_DOWNLOAD_LIMIT:
            raise HTTPException(status_code=429, detail={"code": 429, "message": "too many concurrent downloads, retry later"})
        _pkg_download_count += 1
    _log_worker_package("public", "", phase="start")
    from src.kernel import worker_package as wp
    try:
        if _obs_package_source_enabled():
            return _serve_obs_worker_package("public")
        from fastapi.responses import FileResponse, Response
        from src.kernel.worker_package import build_package
        try:
            pkg = build_package()
        except Exception as e:
            log.warning("worker package download build failed route=public: %s", e)
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"build worker package failed: {e}"})
        if not pkg or not os.path.isfile(pkg):
            log.warning("worker package download artifact missing route=public")
            raise HTTPException(status_code=500, detail={"code": 500, "message": "worker package not found"})
        _log_worker_package("public", pkg, phase="package")
        if os.environ.get("GRAPE_WORKER_NGINX_REDIRECT", "").lower() in ("1", "true", "yes"):
            _nginx_path = pkg[1:] if pkg.startswith("/") else pkg
            _log_worker_package("public", pkg, phase="end")
            from fastapi.responses import Response
            return Response(
                headers={
                    "Content-Type": "application/gzip",
                    "Content-Disposition": f'attachment; filename="grape-worker.tar.gz"',
                    "X-Accel-Redirect": f"/_internal/{_nginx_path}",
                },
                status_code=200,
            )
        _log_worker_package("public", pkg, phase="end")
        from fastapi.responses import FileResponse
        return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")
    finally:
        with _pkg_download_lock:
            _pkg_download_count -= 1


@router.get("/install/package")
def runtime_install_package(credential_id: int = Depends(_require_credential)):
    if _obs_package_source_enabled():
        return _serve_obs_worker_package("install-package")
    from fastapi.responses import FileResponse
    from src.kernel.worker_package import build_package
    try:
        pkg = build_package()
    except Exception as e:
        raise HTTPException(status_code=500, detail={"code": 500, "message": f"build worker package failed: {e}"})
    if not pkg or not os.path.isfile(pkg):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "worker package not found"})
    return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")




def engine_onboarding_repo_key(repo: str) -> str:
    raw = (repo or "").strip()
    if not raw or ":" not in raw:
        return ""
    from src.kernel.repo_key import to_repo_key
    return to_repo_key(raw)


@router.get("/engine-onboarding", operation_id="runtime_engine_onboarding",
            summary="Engine onboarding status for one-click deployments",
            description="Returns server_base_url (auto-healed via Host header), one-click worker install commands, "
                        "local engine discovery results, and registered remote engines. needs_worker=true when no "
                        "usable engine exists (only the default offline opencode record), guiding the user to attach "
                        "an engine machine via an rta_ credential instead of installing engines in-place.")
def runtime_engine_onboarding(repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.mgmt.public import get_server_base_url
    from src.kernel.org_scope import normalize_org_id as _org_key
    from src.domains.runtime.engine.executor import discover_backends
    from src.kernel.repo_key import from_repo_key

    base = (get_server_base_url() or "").rstrip("/")
    local = discover_backends()
    remote = []
    _user_visible = []
    _user = user.get("username") or ""
    _uid = str(user.get("id") or "")
    _org_id = user.get("org_id", 0) or 0
    _org_self_key = _org_key(_org_id)
    _rk = engine_onboarding_repo_key(repo or "")
    degraded = False
    degraded_reason = ""
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:

            c.execute(
                "SELECT ar.id, ar.name, ar.status, "
                "COALESCE(NULLIF(ar.host_name,''), ar.display_name, ar.name) AS device_name, "
                "ar.scope, ar.repo_key, ar.org_id "
                "FROM agent_runtimes ar "
                "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                "WHERE ar.status='online' "
                "AND (ar.scope='global' OR ar.owner_id=? OR LOWER(rc.owner_name)=LOWER(?)) "
                "ORDER BY ar.id",
                (_uid, _user),
            )
            _cols = [d[0] for d in (c.description or [])]
            _all = [{k: row[i] for i, k in enumerate(_cols)} for row in (c.fetchall() or [])]
            _all = [e for e in _all
                    if e.get("scope") in ("user", "local")
                    or _org_key(e) in ("", _org_self_key)]
            _user_visible = _all
            if _rk:
                remote = [e for e in _all if e.get("scope") != "repo" or e.get("repo_key") == _rk]
            else:
                remote = [e for e in _all if e.get("scope") != "repo"]
    except Exception as e:
        degraded = True
        degraded_reason = "query_failed"
        _route = "unknown"
        try:
            _route = _dbreg.route_of("runtime")
        except _dbreg.DomainUnavailable:
            _route = "unavailable"
            degraded_reason = "runtime_domain_unavailable"
        except Exception as _re:
            _route = f"unknown:{type(_re).__name__}"
        log.warning(
            f"engine-onboarding: agent_runtimes read degraded ({degraded_reason}) — "
            f"route={_route} target_db=runtime pid={os.getpid()} "
            f"host={_dbreg.host_label()}: {e}")

    local_usable = [e["name"] for e in local if e.get("installed")]
    needs_worker = not local_usable and not _user_visible
    return {
        "server_base_url": base,
        "install_cmd_linux": f"curl -fsSL {base}/api/runtime/install | bash -s -- --server {base} --token <rta_凭据>",
        "install_cmd_windows": f"irm {base}/api/runtime/install.ps1 | iex  # -Token <rta_凭据> -Server {base}",
        "credential_api": f"POST {base}/api/settings/runtime-credentials",
        "local_engines": local,
        "remote_engines": remote,
        "needs_worker": needs_worker,
        "degraded": degraded,
        "engines_unavailable_reason": degraded_reason,
    }


def _scan_engine_skills_detail(engine_name: str) -> list[dict]:
    from src.domains.runtime.engine.agent import _scan_local_skills
    import os as _os

    all_skills = _scan_local_skills()
    engine_key = (engine_name or "").strip().lower()
    skill_names = []
    for entry in all_skills:
        if (entry.get("engine") or "").strip().lower() == engine_key:
            skill_names = entry.get("skills") or []
            break

    from src.domains.runtime.engine.os_adapter import engine_skill_dirs, extra_skill_dirs
    scan_dirs = list(engine_skill_dirs(engine_key))
    scan_dirs.extend(extra_skill_dirs())

    skill_details = []
    for sname in skill_names:
        detail = {"name": sname, "description": "", "path": "", "file_count": 0, "provider": engine_name}
        for base_dir in scan_dirs:
            p1 = _os.path.join(base_dir, sname)
            if _os.path.isfile(_os.path.join(p1, "SKILL.md")):
                detail["path"] = p1
                break
            if _os.path.isdir(base_dir):
                for cat in _os.listdir(base_dir):
                    p2 = _os.path.join(base_dir, cat, sname)
                    if _os.path.isfile(_os.path.join(p2, "SKILL.md")):
                        detail["path"] = p2
                        break
                if detail["path"]:
                    break
        if detail["path"]:
            try:
                with open(_os.path.join(detail["path"], "SKILL.md"), "r", encoding="utf-8") as f:
                    content = f.read()
                if content.startswith("---"):
                    end = content.find("---", 3)
                    if end > 0:
                        fm = content[3:end]
                        for line in fm.split("\n"):
                            if line.strip().startswith("description:"):
                                desc = line.split("description:", 1)[1].strip()
                                desc = desc.strip("\"'")
                                if desc:
                                    detail["description"] = desc[:200]
                                break
            except Exception:
                pass
            try:
                detail["file_count"] = sum(1 for _ in _os.walk(detail["path"]))
            except Exception:
                pass
        skill_details.append(detail)
    return skill_details


@router.post("/runtimes/{runtime_id}/refresh-skills", operation_id="runtime_refresh_skills", summary="Rescan runtime skills", description="Rescans an engine's local skills and returns the detail list. Local engines scan directly; remote workers set pending_skill_scan and report on the next claim.")
@audited
def runtime_refresh_skills(runtime_id: int, force: bool = False,
                           user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt import public as _mgmt_pub
    _mgmt_pub.check_runtime_owner_or_admin(runtime_id, user)
    with _runtime_cursor() as c:
        c.execute("SELECT name, credential_id, pending_skill_scan, skill_scan_result FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    engine_name, cred_id, pending, scan_result = row[0], row[1], row[2], row[3]

    if cred_id == 0:
        skill_details = _scan_engine_skills_detail(engine_name)
        _ls_json = json.dumps([s["name"] for s in skill_details], ensure_ascii=False)
        with _runtime_cursor() as c:
            c.execute("UPDATE agent_runtimes SET local_skills=?, skill_scan_result=?, pending_skill_scan=0 WHERE id=?",
                      (_ls_json, json.dumps(skill_details, ensure_ascii=False), runtime_id))
            if not _dbreg.uses_own_dsn("runtime"):
                db.commit()
        return {"skills": skill_details, "count": len(skill_details), "status": "done"}

    if pending:
        if scan_result:
            return {"skills": json.loads(scan_result), "count": len(json.loads(scan_result)),
                    "status": "done", "cached": True}
        return {"status": "pending", "skills": [], "count": 0}

    if scan_result and not force:
        _cached = json.loads(scan_result)
        return {"skills": _cached, "count": len(_cached), "status": "done", "cached": True}

    with _runtime_cursor() as c:
        c.execute("UPDATE agent_runtimes SET pending_skill_scan=1, skill_scan_result='' WHERE id=?", (runtime_id,))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    return {"status": "pending", "skills": [], "count": 0}


@router.post("/runtimes/{runtime_id}/skills-report")
def runtime_skills_report(runtime_id: int, body: dict, credential_id: int = Depends(_require_credential)):
    with _runtime_cursor() as c:
        c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row or row[0] != credential_id:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "runtime not owned by credential"})

    skills = body.get("skills") or []
    skill_names = [s.get("name", "") for s in skills if s.get("name")]
    _ls_json = json.dumps(skill_names, ensure_ascii=False)
    _result_json = json.dumps(skills, ensure_ascii=False)

    with _runtime_cursor() as c:
        c.execute("UPDATE agent_runtimes SET local_skills=?, skill_scan_result=?, pending_skill_scan=0 WHERE id=?",
                  (_ls_json, _result_json, runtime_id))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    return {"status": "ok"}





def _apply_tag_rules(tags: list[str]) -> list[str]:
    tag_set = set(tags)
    has_all = "all" in tag_set
    has_others = tag_set & AGENT_TAGS

    if has_all and has_others:
        tag_set.discard("all")
    elif has_others and len(has_others) == len(AGENT_TAGS):
        tag_set = {"all"}

    return sorted(tag_set)


@router.get("/runtimes/{runtime_id}/role-tags", operation_id="runtime_role_tags", summary="Runtime role tags", description="Role tags of an engine (web admin view).")
def get_runtime_tags(runtime_id: int, user: dict = Depends(require_runtime_visible)):
    from src.kernel.session_manager import db, db_lock
    with _domain_cursor("runtime") as c:
        c.execute("SELECT agent_tags FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    return {"tags": json.loads(row[0]) if row[0] else []}


@router.put("/runtimes/{runtime_id}/tags", operation_id="runtime_tags_set", summary="Set role tags", description="Sets an engine's role tags (mutual-exclusion applied). engine_capabilities is the single source; agent_tags is the derived cache. Write permission is layered (Issue #3396, 2026-11-24): locally-attached engines (credential_id=0) accept any authenticated user; credential-backed engines accept only a platform admin, the credential owner, or an owner/admin of the credential's org; session_token is always 403. Tag values are domain-validated (400 INVALID_ROLE_TAGS) and empty tag sets are rejected (400 EMPTY_ROLE_TAGS, at least one role must remain).")
@audited
def set_runtime_tags(runtime_id: int, body: dict, request: Request,
                     user: dict = Depends(require_runtime_owner_or_admin)):
    from datetime import datetime, timezone
    from src.domains.mgmt.public import sync_agent_tags
    _raw_tags = [str(t).strip().lower() for t in (body.get("tags") or []) if str(t).strip()]
    _allowed = {"all"} | set(AGENT_TAGS)
    _bad = sorted({t for t in _raw_tags if t not in _allowed})
    if _bad:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_ROLE_TAGS",
            "message": f"无效的角色标签：{', '.join(_bad)}；允许的值为 all 或 {', '.join(sorted(AGENT_TAGS))}",
        })
    tags = _apply_tag_rules(_raw_tags)
    if not tags:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "EMPTY_ROLE_TAGS",
            "message": "至少要保留一个角色（勾选「全能」或任一角色），不能全部取消——空角色会让该引擎对任何任务都不再可选",
        })
    now = datetime.now(timezone.utc).isoformat()
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag NOT LIKE '%:%'",
                  (runtime_id,))
        for tag in tags:
            try:
                c.execute(
                    "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
                    "VALUES (?,?,1,50,1,?,?)",
                    (runtime_id, tag, now, now)
                )
            except Exception:
                pass
        c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (runtime_id,))
        sync_agent_tags(runtime_id)
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime tags set: rid={runtime_id} tags={tags} (engine_capabilities → agent_tags synced)")
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("engine_tag_change", operator_id=user.get("id") or 0,
                   ip=_client_ip(request),
                   detail={"runtime_id": runtime_id, "action": "set", "tags": list(tags),
                           "operator": user.get("username") or "",
                           "source": "runtime_tags_set"})
    except Exception as _ae:
        log.warning(f"Runtime tags audit failed: rid={runtime_id}: {_ae}")
    return {"tags": tags}


class BroadcastBody(BaseModel):
    enabled: bool = True


@router.put("/runtimes/{runtime_id}/broadcast", operation_id="runtime_broadcast_set", summary="Set broadcast participation", description="Sets whether an engine participates in the broadcast pool (Issue #5326). Enabled engines claim broadcast/tag pool tasks (agent_tasks.runtime_id=0); disabled engines stop claiming pool tasks but still receive task-level bound/directed work (runtime_id=<id>). Write permission is the same layered check as role-tag editing (require_runtime_owner_or_admin): locally-attached engines accept any authenticated user; credential-backed engines accept only a platform admin, the credential owner, or an owner/admin of the credential's org; session_token is always 403. Missing runtime -> 404, invalid runtime_id -> 400.")
@audited
def set_runtime_broadcast(runtime_id: int, body: BroadcastBody, request: Request,
                          user: dict = Depends(require_runtime_owner_or_admin)):
    _enabled = 1 if body.enabled else 0
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        c.execute("UPDATE agent_runtimes SET broadcast_enabled=? WHERE id=?",
                  (_enabled, runtime_id))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime broadcast set: rid={runtime_id} broadcast_enabled={_enabled}")
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("engine_broadcast_change", operator_id=user.get("id") or 0,
                   ip=_client_ip(request),
                   detail={"runtime_id": runtime_id, "action": "set",
                           "broadcast_enabled": _enabled,
                           "operator": user.get("username") or "",
                           "source": "runtime_broadcast_set"})
    except Exception as _ae:
        log.warning(f"Runtime broadcast audit failed: rid={runtime_id}: {_ae}")
    return {"runtime_id": runtime_id, "broadcast_enabled": _enabled}


class MaxConcurrentBody(BaseModel):
    max_concurrent: int = 20


@router.put("/runtimes/{runtime_id}/max-concurrent", operation_id="runtime_max_concurrent_set", summary="Set max concurrent", description="Sets the engine-level max concurrency.")
@audited
def set_runtime_max_concurrent(runtime_id: int, body: MaxConcurrentBody,
                                user: dict = Depends(require_no_session_token)):
    _require_runtime_admin(runtime_id, user)
    if body.max_concurrent < 1 or body.max_concurrent > 100:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "max_concurrent 必须在 1-100 之间"})
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        try:
            from src.domains.runtime.engine.sandbox_capacity import SOURCE_MANUAL as _SRC_MANUAL
            _has_src, _has_base = True, True
            try:
                from src.kernel.ddl_safety import table_columns as _tcols
                _cols = set(_tcols(c, "agent_runtimes") or [])
                _has_src = "max_concurrent_source" in _cols
                _has_base = "max_concurrent_base" in _cols
            except Exception:
                _has_src, _has_base = False, False
            if _has_src and _has_base:
                c.execute("UPDATE agent_runtimes SET max_concurrent=?, "
                          "max_concurrent_source=?, max_concurrent_base=0 WHERE id=?",
                          (body.max_concurrent, _SRC_MANUAL, runtime_id))
            elif _has_src:
                c.execute("UPDATE agent_runtimes SET max_concurrent=?, "
                          "max_concurrent_source=? WHERE id=?",
                          (body.max_concurrent, _SRC_MANUAL, runtime_id))
            else:
                c.execute("UPDATE agent_runtimes SET max_concurrent=? WHERE id=?",
                          (body.max_concurrent, runtime_id))
        except Exception as _e:
            log.warning(f"set max_concurrent source=manual failed for runtime {runtime_id}: {_e}")
            c.execute("UPDATE agent_runtimes SET max_concurrent=? WHERE id=?",
                      (body.max_concurrent, runtime_id))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime max_concurrent set: rid={runtime_id} max_concurrent={body.max_concurrent}")
    return {"max_concurrent": body.max_concurrent}



@router.get("/scene-tags", operation_id="runtime_scene_tags_list", summary="List scene tags", description="All scenes and their available role tags for the scene picker: [{name, display_name, roles: [...]}].")
def list_scene_tags(user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.public import list_scene_market
    scenes, _ = list_scene_market(limit=0)
    result = []
    for s in scenes:
        nodes = json.loads(s.get("nodes_json") or "[]") if isinstance(s.get("nodes_json"), str) else (s.get("nodes_json") or [])
        roles = []
        for n in nodes:
            if isinstance(n, dict) and n.get("tag") and n["tag"] not in roles:
                roles.append(n["tag"])
        result.append({
            "name": s["name"],
            "display_name": s.get("display_name") or s["name"],
            "roles": roles,
        })
    return {"scenes": result}


@router.get("/runtimes/{runtime_id}/scene-tags", operation_id="runtime_scene_tags_get", summary="Runtime scene tags", description="Scene tags of an engine.")
def get_runtime_scene_tags(runtime_id: int, user: dict = Depends(require_runtime_visible)):
    with _domain_cursor("runtime") as c:
        c.execute("SELECT scene_tags FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    tags = json.loads(row[0]) if row[0] else ["default"]
    return {"scene_tags": tags}


class SceneTagsBody(BaseModel):
    scene_tags: list[str] = ["default"]


@router.put("/runtimes/{runtime_id}/scene-tags", operation_id="runtime_scene_tags_set", summary="Set runtime scene tags", description="Sets an engine's scene tags (metadata constraining selectable role tags).")
@audited
def set_runtime_scene_tags(runtime_id: int, body: SceneTagsBody,
                            user: dict = Depends(require_no_session_token)):
    _require_runtime_admin(runtime_id, user)
    tags = body.scene_tags or ["default"]
    seen = set()
    deduped = []
    for t in tags:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        row = c.execute("SELECT r.name, COALESCE(r.credential_id,0), COALESCE(r.scope,'global'), "
                        "COALESCE(r.engine_uid,''), COALESCE(rc.scope,''), COALESCE(r.runtime_info,'') "
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.id=?", (runtime_id,)).fetchone()
        c.execute("UPDATE agent_runtimes SET scene_tags=? WHERE id=?", (json.dumps(deduped, ensure_ascii=False), runtime_id))
        if row:
            from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
            _cid = row[1] or 0
            _cred_scope = (row[4] or row[2] or "global") if _cid else (row[2] or "global")
            _et_c = ""
            try:
                _et_c = (json.loads(row[5] or "{}").get("engine_type") or "")
            except Exception:
                _et_c = ""
            sync_derived_agent_tags(c, runtime_id, row[0], _cred_scope, deduped, row[3] or "",
                                    engine_type=_et_c)
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime scene_tags set: rid={runtime_id} scene_tags={deduped} (derived tags synced)")
    return {"scene_tags": deduped}



class AliasBody(BaseModel):
    alias: str = ""


@router.put("/runtimes/{runtime_id}/alias", operation_id="runtime_alias_set", summary="Set runtime alias", description="Sets an engine alias; an empty string clears it.")
@audited
def set_runtime_alias(runtime_id: int, body: AliasBody,
                       user: dict = Depends(require_no_session_token)):
    _require_runtime_admin(runtime_id, user)
    alias = (body.alias or "").strip()
    if len(alias) > 64:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "alias 最长 64 字符"})
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        c.execute("UPDATE agent_runtimes SET alias=? WHERE id=?", (alias, runtime_id))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime alias set: rid={runtime_id} alias={alias!r}")
    return {"alias": alias}




def _relay_target() -> str:
    return (os.environ.get("OTLP_RELAY_TARGET") or "").strip()


_relay_warn_ts = 0.0
_relay_selfcheck_done = False


def _warn_relay_disabled() -> None:
    global _relay_warn_ts
    now = datetime.now(timezone.utc).timestamp()
    if now - _relay_warn_ts < 600:
        return
    _relay_warn_ts = now
    log.warning("trace relay disabled: OTLP_RELAY_TARGET 未配置，worker trace 出口返回 "
                "503（仅影响 trace 上报，不影响业务）。该变量应为 LGTM 的 OTLP/HTTP "
                "基址且不含 /v1/traces（如 http://<lgtm-host>:4318），在进程环境变量 "
                "（.env / systemd EnvironmentFile）中配置后中继即启用。")


RELAY_DISABLED_HEADER = "X-Grape-Trace-Relay"

from fastapi.responses import Response as _RelayResponse


_RELAY_COUNTER_ANCHOR = "_grape_trace_relay_requests_total"


def _relay_counter():
    from src.domains.insight import public as _obs_public

    _relay_reg = _obs_public.prometheus_registry()
    _existing = getattr(_relay_reg, _RELAY_COUNTER_ANCHOR, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter as _PC

    _counter = _PC("grape_trace_relay_requests_total",
                   "Trace relay requests forwarded to LGTM",
                   ["status"], registry=_relay_reg)
    try:
        setattr(_relay_reg, _RELAY_COUNTER_ANCHOR, _counter)
    except Exception as _anchor_e:
        log.debug(f"trace relay counter anchor unavailable: "
                  f"{type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_relay_total = None
try:
    _relay_total = _relay_counter()
except Exception as _relay_metric_e:
    _relay_total = None
    log.warning(f"trace relay counter unavailable: "
                f"{type(_relay_metric_e).__name__}: {_relay_metric_e}")


def _relay_count(status: str) -> None:
    if _relay_total is None:
        return
    try:
        _relay_total.labels(status=status).inc()
    except Exception:
        pass


def trace_relay_selfcheck() -> dict:
    global _relay_selfcheck_done
    target = _relay_target()
    endpoint = (target.rstrip("/") + "/v1/traces") if target else ""
    misconfigured = bool(target) and target.rstrip("/").endswith("/v1/traces")
    info = {"enabled": bool(target),
            "upstream": target,
            "endpoint": endpoint,
            "misconfigured": misconfigured}
    if _relay_selfcheck_done:
        return info
    _relay_selfcheck_done = True
    if not target:
        _warn_relay_disabled()
    else:
        if misconfigured:
            log.warning(
                "[trace-relay] selfcheck: OTLP_RELAY_TARGET must be the OTLP/HTTP "
                "base endpoint without the /v1/traces suffix; got "
                f"{target!r}. Forwarded URL would be {endpoint}, which the upstream "
                "rejects (404) — status=\"404\" does not match the 503 alert, so "
                "the relay fails silently.")
        log.info(f"[trace-relay] selfcheck: enabled — forwarding to {endpoint}")
    return info


@router.post("/traces", operation_id="runtime_traces_relay",
             summary="Relay worker OTLP traces to LGTM",
             description="Transparently forwards worker OTLP/HTTP trace exports to the LGTM "
                         "OTLP endpoint (env OTLP_RELAY_TARGET). Workers authenticate with "
                         "their existing runtime token. Failures pass through the upstream "
                         "status; LGTM unreachability returns 502 (worker exporters retry/drop "
                         "asynchronously, zero business impact).")
async def runtime_traces_relay(request: Request,
                               credential_id: int = Depends(_require_credential)):
    target = _relay_target()
    if not target:
        _warn_relay_disabled()
        _relay_count("503")
        return _RelayResponse(status_code=503,
                              content='{"detail":"trace relay disabled"}',
                              media_type="application/json",
                              headers={RELAY_DISABLED_HEADER: "disabled"})
    _max_body = int(os.environ.get("GRAPE_TRACE_RELAY_MAX_BODY", str(2 * 1024 * 1024)))
    if int(request.headers.get("content-length") or 0) > _max_body:
        return _RelayResponse(status_code=413,
                              content='{"detail":"payload too large"}',
                              media_type="application/json")
    try:
        body = await request.body()
    except ClientDisconnect:
        _relay_count("client_disconnect")
        log.info("trace relay client disconnected before body read: "
                 f"request_id={request.scope.get('request_id') or '-'} "
                 f"content_length={request.headers.get('content-length') or '-'}")
        return _RelayResponse(status_code=204)
    if len(body) > _max_body:
        return _RelayResponse(status_code=413,
                              content='{"detail":"payload too large"}',
                              media_type="application/json")
    ctype = request.headers.get("content-type", "application/x-protobuf")
    cenc = request.headers.get("content-encoding", "")
    fwd_headers = {"Content-Type": ctype}
    if cenc:
        fwd_headers["Content-Encoding"] = cenc
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as hc:
            r = await hc.post(target.rstrip("/") + "/v1/traces",
                              content=body, headers=fwd_headers)
        _relay_count(str(r.status_code))
        return _RelayResponse(status_code=r.status_code, content=r.content,
                              media_type=r.headers.get("content-type", "application/x-protobuf"))
    except Exception as e:
        _relay_count("relay_unreachable")
        log.warning(f"trace relay unreachable: {type(e).__name__}")
        return _RelayResponse(status_code=502,
                              content='{"detail":"lgtm unreachable"}',
                              media_type="application/json")


@router.get("/whoami")
def runtime_whoami(cred: CredentialContext = Depends(_require_credential_ctx)):
    with _domain_cursor("runtime") as c:
        c.execute(
"SELECT name, cred_type, platform, credential_uid, last_seen_at, "
            "credential_rejected_at, credential_reject_reason, credential_state_reset_at "
            "FROM runtime_credentials WHERE id=? AND status='active'",
            (cred.id,))
        row = c.fetchone()
        _cred_max = _credential_max_concurrent(c, cred.id)
    if not row:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "RUNTIME_CREDENTIAL_INVALID", "message": "runtime credential revoked or not found"})
    name, cred_type, platform = row[0] or "", (row[1] or "worker").lower(), (row[2] or "").lower()
    _cred_uid = (row[3] if len(row) > 3 else "") or ""
    _last_seen = (row[4] if len(row) > 4 else "") or ""
    return {
        "credential_id": cred.id,
        "name": name,
        "cred_type": cred_type,
        "platform": platform,
        "scope": cred.scope,
        "credential_uid": _cred_uid,
        "credential_rejected_at": (row[5] if len(row) > 5 else "") or "",
        "credential_reject_reason": (row[6] if len(row) > 6 else "") or "",
        "credential_state_reset_at": (row[7] if len(row) > 7 else "") or "",
        "max_concurrent": _cred_max,
        "last_seen_at": _last_seen,
    }



class SandboxStatusBody(BaseModel):
    issue_id: "int | str" = ""
    repo_key: str = ""
    sandbox_id: str = ""
    provider: str = ""
    state: str = ""
    agent_installed: int = 0
    template_id: str = ""
    template_name: str = ""
    engine_type: str = ""
    provider_id: "int | str" = ""
    error: str = ""
    event_type: str = ""
    event_seq: "int | str" = ""
    instance_id: str = ""
    worker_id: str = ""
    generation: int = 0
    observed_at: str = ""
    desired_state: str = ""
    tombstone: int = 0

    @field_validator("issue_id", "provider_id", mode="before")
    @classmethod
    def _normalize_id_to_str(cls, v):
        if v is None:
            return ""
        if isinstance(v, str):
            return v
        if isinstance(v, bool):
            raise ValueError("must be a string or integer")
        if isinstance(v, int):
            return str(v)
        raise ValueError("must be a string or integer")


def _get_task_row(task_id: str):
    _tid = str(task_id or "").strip()
    if not _tid:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "TASK_NOT_FOUND", "message": "task not found"})
    try:
        from src.kernel import db_registry as _dbreg
        with _dbreg.cursor_for("runtime") as c:
            c.execute("SELECT user_id, repo_key FROM agent_tasks WHERE id=?", (_tid,))
            row = c.fetchone()
    except HTTPException:
        raise
    except Exception as _e:
        log.warning(f"task owner lookup failed task={_tid}: {_e}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "TASK_LOOKUP_FAILED",
            "message": "task owner lookup failed"})
    if not row:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "TASK_NOT_FOUND", "message": "task not found"})
    return row


def _get_task_user_id(task_id: str) -> str:
    row = _get_task_row(task_id)
    return str(row[0] or "")


def _get_task_repo_key(task_id: str) -> str:
    row = _get_task_row(task_id)
    return row[1] or ""


def _check_task_access(task_id: str, cred: CredentialContext) -> int:
    if cred.scope == 'global':
        return _get_task_user_id(task_id)

    if cred.scope == 'repo':
        _task_repo = _get_task_repo_key(task_id)
        if cred.repo_key:
            if not _task_repo:
                raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
            try:
                from src.kernel.repo_key import from_repo_key
                _cred_norm = (from_repo_key(cred.repo_key) or cred.repo_key).strip()
                _task_norm = (from_repo_key(_task_repo) or _task_repo).strip()
            except Exception:
                _cred_norm, _task_norm = cred.repo_key.strip(), _task_repo.strip()
            if _cred_norm != _task_norm:
                raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        return _get_task_user_id(task_id)

    if cred.scope == 'user':
        _task_user_id = _get_task_user_id(task_id)
        _cred_user_id = str(cred.owner_id or "")
        if not _task_user_id:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        if _cred_user_id and _cred_user_id != _task_user_id:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        return _task_user_id

    return _get_task_user_id(task_id)


class SandboxObservedBody(BaseModel):
    provider_id: "int | str" = ""
    instance_id: str = ""
    sandbox_id: str = ""
    state: str = "running"
    generation: int = 0
    observed_at: str = ""
    task_id: str = ""
    template_id: str = ""
    template_name: str = ""
    engine_type: str = ""

    @field_validator("provider_id", mode="before")
    @classmethod
    def _norm_obs_pid(cls, v):
        return str(v if v is not None else "")


class SandboxObservedBatchBody(BaseModel):
    events: list[SandboxObservedBody] = []


def _validate_observed_task(task_id: str, provider_id: str, cred) -> str:
    _task = str(task_id or "")
    if not _task:
        return ""
    if _task.startswith("probe:"):
        return ""
    _check_task_access(_task, cred)
    _ctx = _task_provider_context(_task)
    _tpid = str(_ctx.get("provider_id") or "")
    if _tpid and str(provider_id or "") != _tpid:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
            "message": "observed task belongs to another provider"})
    return _task


def _apply_sandbox_observed(body: SandboxObservedBody, cred, worker_id: str) -> bool:
    from datetime import datetime, timezone
    from src.kernel.sandbox_states import LIVE_SANDBOX_STATES
    _pid = str(body.provider_id or "")
    _sid = str(body.sandbox_id or "").strip()
    if not _pid or not _sid:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "provider_id/sandbox_id required"})
    _state = str(body.state or "running").strip()[:32]
    _gen = max(0, int(body.generation or 0))
    _now = datetime.now(timezone.utc).isoformat()
    _obs = str(body.observed_at or _now)[:64]
    _iid = str(getattr(body, "instance_id", "") or "")
    if _state not in _REPORTABLE_SANDBOX_STATES:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "SANDBOX_STATE_INVALID",
            "message": f"state '{_state}' is not reportable"})
    _task = _validate_observed_task(getattr(body, "task_id", ""), _pid, cred)
    _tpl_id = str(getattr(body, "template_id", "") or "").strip()[:191]
    _tpl_name = str(getattr(body, "template_name", "") or "").strip()[:255]
    _eng_type = str(getattr(body, "engine_type", "") or "").strip()[:64]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, task_id FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
                  (_sid,))
        _rowp = c.fetchone()
        if _rowp is not None and str(_rowp[0] or "") not in ("", _pid):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "sandbox row belongs to another provider"})
        _existing_task = str(_rowp[1] or "") if _rowp is not None else ""
        if _existing_task and _task and _existing_task != _task:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_TASK_MISMATCH",
                "message": "sandbox row belongs to another task"})
        if _iid:
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET provider_id=?, sandbox_id=CASE WHEN ?!='' THEN ? ELSE sandbox_id END, "
                "state=?, observed_at=?, worker_id=?, generation=CASE WHEN ?>0 THEN ? ELSE generation+1 END, "
                "last_refresh_at=?, task_id=CASE WHEN ?!='' THEN ? ELSE task_id END, "
                "template_id=CASE WHEN ?!='' THEN ? ELSE template_id END, "
                "template_name=CASE WHEN ?!='' THEN ? ELSE template_name END, "
                "engine_type=CASE WHEN ?!='' THEN ? ELSE engine_type END "
                "WHERE id=? AND (provider_id=? OR provider_id='') "
                "AND (?=0 OR ?>generation OR (?=generation AND state=?)) "
                "AND (state NOT IN ('killed','lost') OR ? IN ('killed','lost'))",
                (_pid, _sid, _sid, _state, _obs, worker_id, _gen, _gen, _now,
                 _task, _task,
                 _tpl_id, _tpl_id, _tpl_name, _tpl_name, _eng_type, _eng_type, _iid,
                 _pid, _gen, _gen, _gen, _state, _state))
            if int(c.rowcount or 0) > 0:
                db.commit()
                return True
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET provider_id=?, state=?, observed_at=?, "
            "worker_id=?, generation=CASE WHEN ?>0 THEN ? ELSE generation+1 END, "
            "desired_state=CASE WHEN ? IN ('killed','lost') THEN ? ELSE desired_state END, "
            "last_refresh_at=?, task_id=CASE WHEN ?!='' THEN ? ELSE task_id END, "
            "template_id=CASE WHEN ?!='' THEN ? ELSE template_id END, "
            "template_name=CASE WHEN ?!='' THEN ? ELSE template_name END, "
            "engine_type=CASE WHEN ?!='' THEN ? ELSE engine_type END "
            "WHERE sandbox_id=? AND (provider_id=? OR provider_id='') "
            "AND (?=0 OR ?>generation OR (?=generation AND state=?)) "
            "AND (state NOT IN ('killed','lost') OR ? IN ('killed','lost'))",
            (_pid, _state, _obs, worker_id, _gen, _gen, _state, _state, _now,
             _task, _task,
             _tpl_id, _tpl_id, _tpl_name, _tpl_name, _eng_type, _eng_type, _sid,
             _pid, _gen, _gen, _gen, _state, _state))
        applied = int(c.rowcount or 0) > 0
        if not applied:
            from src.kernel.sandbox_uid import new_row_uid as _nru_obs
            _ins_state, _ins_error = _state, ""
            if _state in LIVE_SANDBOX_STATES and not _task and not _tpl_id:
                _ins_state = "lost"
                _ins_error = ("unattributed observed sandbox: no task_id and no template metadata; "
                              "recorded lost until ownership is established")[:500]
            c.execute(
                "INSERT OR IGNORE INTO grape_t_cloud_sandboxes "
                "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
                "last_refresh_at, agent_installed, task_id, created_by, template_id, template_name, "
                "engine_type, last_error, desired_state, observed_at, worker_id, generation) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_nru_obs(), "", "", _sid, "", _pid, _ins_state, _now, _now, 0,
                 _task, 0, _tpl_id, _tpl_name, _eng_type, _ins_error,
                 _ins_state, _obs, worker_id, _gen or 1))
            applied = int(c.rowcount or 0) > 0
        db.commit()
    return applied



@router.post("/sandbox-instances/observed")
def runtime_sandbox_observed(body: SandboxObservedBody,
                             cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
    _pid = str(body.provider_id or "")
    try:
        _allowed = sandbox_provider_ids_by_credential(int(cred.id)) or []
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"code": 503, "message": "provider auth unavailable"}) from exc
    if _pid not in _allowed:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "provider not bound to credential"})
    _obs_task = str(getattr(body, "task_id", "") or "").strip()
    if _obs_task and not _obs_task.startswith("probe:"):
        _tctx = _task_provider_context(_obs_task)
        if not _tctx:
            log.warning(f"observed rejected reason=task_not_found "
                        f"credential={int(cred.id)} task={_obs_task} provider={_pid}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_TASK_NOT_FOUND",
                "message": "observed task does not exist"})
        _tpid = str(_tctx.get("provider_id") or "")
        if _tpid and _tpid != _pid:
            log.warning(f"observed rejected reason=task_provider_mismatch "
                        f"credential={int(cred.id)} task={_obs_task} "
                        f"task_provider={_tpid} provider={_pid}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "observed task belongs to another provider"})
    _worker_id = f"credential:{int(cred.id)}"
    applied = _apply_sandbox_observed(body, cred, _worker_id)
    return {"status": "ok", "applied": applied, "sandbox_id": body.sandbox_id,
            "state": _state_of(body), "generation": int(body.generation or 0)}


def _state_of(body) -> str:
    return str(body.state or "running")


@router.post("/sandbox-observations")
def runtime_sandbox_observations(body: SandboxObservedBatchBody,
                                 cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
    try:
        _allowed = set(sandbox_provider_ids_by_credential(int(cred.id)) or [])
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"code": 503, "message": "provider auth unavailable"}) from exc
    _worker_id = f"credential:{int(cred.id)}"
    accepted = rejected = 0
    for ev in (body.events or []):
        if str(ev.provider_id or "") not in _allowed:
            rejected += 1
            continue
        try:
            if _apply_sandbox_observed(ev, cred, _worker_id):
                accepted += 1
            else:
                rejected += 1
        except HTTPException:
            raise
        except Exception:
            rejected += 1
    return {"status": "ok", "accepted": accepted, "rejected": rejected}


def _fill_probe_origin(job_id: str, sandbox_id: str, provider_id: str) -> None:
    try:
        from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
        origin = get_sandbox_origin_port().resolve_probe_origin(
            str(job_id), str(provider_id or ""))
    except Exception as _e:
        log.warning(f"probe origin resolve skipped: {_e}")
        return
    if not origin:
        return
    try:
        from src.kernel import db_registry as _dbreg
        with _dbreg.cursor_for("runtime", write=True) as c:
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET origin_kind='probe', origin_job_id=?, "
                "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END "
                "WHERE sandbox_id=?",
                (str(origin.origin_job_id), str(origin.template_id),
                 str(origin.engine_type), str(sandbox_id)),
            )
    except Exception as _e:
        log.warning(f"probe origin apply failed: {_e}")


def _audit_probe_origin_fill_failed(job_id: str, sandbox_id: str, provider_id: str,
                                    error: BaseException) -> None:
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("background_task_failed",
                   detail={"action": "probe_origin_fill_failed",
                           "job_id": str(job_id),
                           "sandbox_id": str(sandbox_id),
                           "provider_id": str(provider_id or ""),
                           "error_type": type(error).__name__,
                           "error": str(error)[:300]})
    except Exception as _audit_e:
        log.warning(f"probe origin fill audit failed job={job_id}: {_audit_e}")


def _schedule_probe_origin_fill(job_id: str, sandbox_id: str, provider_id: str) -> None:
    try:
        spawn_background(
            _fill_probe_origin, str(job_id), str(sandbox_id), str(provider_id or ""),
            name=f"probe-origin:{job_id}"[:60],
            on_error=lambda exc, _name: _audit_probe_origin_fill_failed(
                job_id, sandbox_id, provider_id, exc))
    except Exception as _e:
        log.warning(f"probe origin thread start failed: {_e}")


_PROBE_JOB_CTX_TTL_SEC = 60.0
_PROBE_JOB_CTX_MAX = 1024
_PROBE_JOB_ACTIVE_STATUS = ("running",)
_probe_job_ctx_cache: "collections.OrderedDict[str, tuple[float, dict]]" = collections.OrderedDict()
_probe_job_ctx_lock = threading.Lock()


def _probe_job_context(job_id: str) -> dict:
    _jid = str(job_id or "").strip()
    if not _jid:
        return {}
    _now = time.monotonic()
    with _probe_job_ctx_lock:
        _hit = _probe_job_ctx_cache.get(_jid)
        if _hit and _hit[0] > _now:
            _probe_job_ctx_cache.move_to_end(_jid)
            return dict(_hit[1])
        if _hit:
            _probe_job_ctx_cache.pop(_jid, None)
    try:
        from src.domains.contracts.sandbox_control import sandbox_probe_job_context
        _ctx = sandbox_probe_job_context(_jid) or {}
    except Exception as _e:
        log.warning(f"probe sandbox-status: job authority lookup failed job={_jid}: {_e}")
        return {}
    if not _ctx or not str(_ctx.get("provider_id") or ""):
        return {}
    if str(_ctx.get("status") or "") in _PROBE_JOB_ACTIVE_STATUS:
        with _probe_job_ctx_lock:
            _probe_job_ctx_cache[_jid] = (_now + _PROBE_JOB_CTX_TTL_SEC, dict(_ctx))
            _probe_job_ctx_cache.move_to_end(_jid)
            while len(_probe_job_ctx_cache) > _PROBE_JOB_CTX_MAX:
                _probe_job_ctx_cache.popitem(last=False)
    return _ctx


def _probe_claim_identity_matches(job: dict, credential_id: int, worker_name: str) -> bool:
    try:
        _cid = int((job or {}).get("claim_credential_id") or 0)
    except (TypeError, ValueError):
        _cid = 0
    if _cid > 0:
        return _cid == int(credential_id)
    _claimed = str((job or {}).get("claimed_by") or "")
    return bool(_claimed) and _claimed == str(worker_name or "")


def _evict_probe_job_context(job_id: str) -> None:
    _jid = str(job_id or "").strip()
    if not _jid:
        return
    with _probe_job_ctx_lock:
        _probe_job_ctx_cache.pop(_jid, None)


def _clear_probe_job_context_cache() -> None:
    with _probe_job_ctx_lock:
        _probe_job_ctx_cache.clear()


def _credential_provider_ids(cred: CredentialContext) -> set[str]:
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
        return {str(x) for x in (sandbox_provider_ids_by_credential(int(cred.id)) or [])}
    except Exception as _e:
        log.warning(f"sandbox-status: provider binding read failed "
                    f"credential={int(cred.id)}: {_e}")
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "error_code": "PROVIDER_AUTH_UNAVAILABLE",
                    "message": "provider binding lookup unavailable"}) from _e


def _apply_killed_status(c, body, *, worker_id: str, now: str, obs: str,
                         expected_provider_id: str = "") -> tuple[bool, str, bool]:
    from src.kernel.sandbox_states import LIVE_SANDBOX_STATES, TERMINAL_SANDBOX_STATES
    _sid = str(getattr(body, "sandbox_id", "") or "")
    _gen = max(0, int(getattr(body, "generation", 0) or 0))
    _live_now = tuple(sorted(LIVE_SANDBOX_STATES))
    _ph = ",".join("?" * len(_live_now))
    _provider_clause = (" AND (provider_id=? OR provider_id='')"
                        if expected_provider_id else "")
    _provider_args = (str(expected_provider_id),) if expected_provider_id else ()
    c.execute(
        "UPDATE grape_t_cloud_sandboxes SET state='killed', last_refresh_at=?, "
        "observed_at=?, worker_id=?, "
        "generation=CASE WHEN ?>generation THEN ? ELSE generation+1 END, "
        "desired_state=CASE WHEN ?!='' THEN ? ELSE desired_state END, "
        "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END "
        f"WHERE sandbox_id=? AND state IN ({_ph}){_provider_clause}",
        (now, obs, worker_id, _gen, _gen,
         getattr(body, "desired_state", "") or "killed",
         getattr(body, "desired_state", "") or "killed",
         getattr(body, "error", "") or "", (getattr(body, "error", "") or "")[:300],
         _sid, *_live_now, *_provider_args),
    )
    if int(getattr(c, "rowcount", 0) or 0) > 0:
        return True, "killed", False
    c.execute("SELECT state FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (_sid,))
    _row = c.fetchone()
    _state = str((_row[0] if _row else "") or "")
    return False, _state, _state in TERMINAL_SANDBOX_STATES


_REPORTABLE_SANDBOX_STATES = frozenset({
    "creating", "running", "killed", "lost", "kill_failed", "setup_failed",
})


def _task_provider_context(task_id: str) -> dict:
    if not str(task_id or "").strip():
        return {}
    try:
        with runtime_read(db) as c:
            c.execute("SELECT t.issue_id, t.repo_key, t.runtime_id, r.provider_id "
                      "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id=t.runtime_id "
                      "WHERE t.id=?", (str(task_id),))
            row = c.fetchone()
    except Exception as _e:
        _msg = str(_e).lower()
        if "no such table" in _msg or "doesn't exist" in _msg or "1146" in _msg:
            return {}
        raise
    if not row:
        return {}
    return {"provider_id": str(row[3] or ""), "issue_id": str(row[0] or ""),
            "repo_key": str(row[1] or ""), "runtime_id": row[2] or 0}


def _sandbox_row_provider(c, sandbox_id: str) -> str:
    c.execute("SELECT provider_id FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
              (str(sandbox_id or ""),))
    row = c.fetchone()
    return None if row is None else str(row[0] or "")


def _apply_sandbox_status_write(*, task_id: str, body: SandboxStatusBody,
                                cred: CredentialContext, created_by: int,
                                origin_kind: str, origin_job_id: str,
                                probe: bool = False,
                                expected_provider_id: str = "") -> dict:
    _now = datetime.now(timezone.utc).isoformat()
    _created = False
    _applied = False
    _write_ok = False
    _ledger_state = ""
    _live_states = tuple(sorted(LIVE_SANDBOX_STATES))
    _ph_live = ",".join("?" * len(_live_states))
    _worker_id = f"credential:{int(cred.id)}"
    _tpl_id, _engine_type = body.template_id, body.engine_type
    if str(body.state or "") not in _REPORTABLE_SANDBOX_STATES:
        log.warning(f"sandbox-status rejected reason=invalid_state "
                    f"credential={int(cred.id)} sandbox={body.sandbox_id or '-'} "
                    f"state={str(body.state or '-')[:32]}")
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "SANDBOX_STATE_INVALID",
            "message": "unsupported sandbox state"})
    try:
        with db_lock:
            _c0 = db.cursor()
            _row_pid = _sandbox_row_provider(_c0, body.sandbox_id)
        if _row_pid is not None and expected_provider_id \
                and _row_pid and _row_pid != str(expected_provider_id):
            log.warning(f"sandbox-status rejected reason=provider_mismatch "
                        f"credential={int(cred.id)} sandbox={body.sandbox_id or '-'} "
                        f"row_provider={_row_pid} expected={expected_provider_id}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "sandbox row belongs to another provider"})
        if body.state == 'killed':
            with db_lock:
                c = db.cursor()
                _obs = (body.observed_at or _now)[:64]
                _applied, _ledger_state, _idempotent = _apply_killed_status(
                    c, body, worker_id=_worker_id, now=_now, obs=_obs,
                    expected_provider_id=expected_provider_id)
                db.commit()
            if _applied:
                _record_lifecycle_event_safely(task_id, body, _now, created=False)
            elif not _idempotent:
                log.warning(f"sandbox-status: killed not applied for "
                            f"{body.sandbox_id or '-'}: row_state={_ledger_state or 'missing'} "
                            f"gen={int(body.generation or 0)}")
            if _idempotent:
                return {"status": "ok", "applied": False, "state": _ledger_state or "killed",
                        "idempotent": True}
            return {"status": "ok", "applied": _applied,
                    "state": _ledger_state or ("killed" if _applied else "")}
        with db_lock:
            c = db.cursor()
            if task_id:
                _sweep_provider = (" AND (provider_id=? OR provider_id='')"
                                   if expected_provider_id else "")
                _sweep_args = ((task_id, body.sandbox_id) + ((str(expected_provider_id),)
                                if expected_provider_id else ()))
                c.execute(
                    "UPDATE grape_t_cloud_sandboxes SET state='stale' "
                    "WHERE task_id=? AND state IN ('running', 'creating') AND sandbox_id != ?"
                    + _sweep_provider, _sweep_args)
            from src.kernel.sandbox_uid import new_row_uid as _nru_cs
            _gen = max(0, int(body.generation or 0)) or 1
            _obs = (body.observed_at or _now)[:64]
            _ins_state, _ins_error = body.state, (body.error or "")
            if probe and not str(body.template_id or "").strip():
                _ins_state = "setup_failed"
                _ins_error = ("probe status missing template_id; refusing normal ledger row "
                              f"(reported state={body.state or '-'})")[:500]
                log.warning(f"sandbox-status: probe {body.sandbox_id or '-'} has no template_id; "
                            f"recorded setup_failed")
            c.execute(
                "INSERT OR IGNORE INTO grape_t_cloud_sandboxes "
                "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
                "last_refresh_at, agent_installed, task_id, created_by, template_id, "
                "template_name, engine_type, last_error, desired_state, observed_at, worker_id, "
                "generation, origin_kind, origin_job_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_nru_cs(), body.issue_id, body.repo_key, body.sandbox_id, body.provider,
                 body.provider_id or "", _ins_state, _now, _now, body.agent_installed,
                 task_id, created_by or 0, _tpl_id, body.template_name,
                 _engine_type, _ins_error, body.desired_state or _ins_state,
                 _obs, _worker_id, _gen, origin_kind, origin_job_id),
            )
            _created = c.rowcount == 1
            _gen = max(0, int(body.generation or 0))
            _obs = (body.observed_at or _now)[:64]
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET provider=?, state=?, last_refresh_at=?, "
                "agent_installed=?, "
                "provider_id=CASE WHEN provider_id IS NOT NULL AND provider_id!='' "
                "THEN provider_id WHEN ?!='' THEN ? ELSE ? END, "
                "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                "template_name=CASE WHEN template_name='' THEN ? ELSE template_name END, "
                "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END, "
                "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END, "
                "observed_at=?, worker_id=?, "
                "origin_kind=CASE WHEN origin_kind IN ('', 'unknown') THEN ? ELSE origin_kind END, "
                "origin_job_id=CASE WHEN origin_kind IN ('', 'unknown') THEN ? ELSE origin_job_id END, "
                "generation=CASE WHEN ?>0 THEN ? ELSE generation+1 END, "
                "desired_state=CASE WHEN ?!='' THEN ? ELSE desired_state END "
                f"WHERE sandbox_id=? AND state IN ({_ph_live}) "
                + ("AND (provider_id=? OR provider_id='')" if expected_provider_id else "")
                + " AND (?=0 OR ?>generation OR (?=generation AND state=?))",
                (body.provider, body.state, _now, body.agent_installed,
                 body.provider_id or "", body.provider_id or "",
                 str(expected_provider_id or ""),
                 body.template_id, body.template_name, body.engine_type,
                 body.error or "", body.error or "", _obs, _worker_id,
                 origin_kind, origin_job_id,
                 _gen, _gen, body.desired_state or "", body.desired_state or "",
                 body.sandbox_id) + _live_states
                + ((str(expected_provider_id),) if expected_provider_id else ())
                + (_gen, _gen, _gen, body.state))
            _applied = bool(_created) or int(getattr(c, "rowcount", 0) or 0) > 0
            c.execute("SELECT state, generation FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
                      (body.sandbox_id,))
            _row = c.fetchone()
            _ledger_state = str((_row[0] if _row else "") or "")
            db.commit()
            _write_ok = True
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"sandbox-status write failed: {e}")
        return {"status": "error", "detail": str(e)}
    if _write_ok and _created and probe and str(body.sandbox_id or ""):
        _schedule_probe_origin_fill(
            str(origin_job_id), str(body.sandbox_id), str(body.provider_id or ""))
    if not _applied:
        log.warning(f"sandbox-status: report not applied for {body.sandbox_id}: "
                    f"ledger state={_ledger_state or '-'} (only live rows advance)")
    _record_lifecycle_event_safely(task_id, body, _now, created=_created)
    return {"status": "ok", "applied": _applied, "state": _ledger_state}


@router.post("/tasks/{task_id}/sandbox-status")
def runtime_sandbox_status(task_id: str, body: SandboxStatusBody, cred: CredentialContext = Depends(_require_credential_ctx)):
    _tid = str(task_id)
    if _tid.startswith("probe:"):
        log.warning(f"sandbox-status rejected reason=use_probe_endpoint "
                    f"credential={int(cred.id)} task={_tid}")
        raise HTTPException(status_code=410, detail={
            "code": 410, "error_code": "USE_PROBE_ENDPOINT",
            "message": "probe sandbox-status must use "
                       "POST /api/runtime/probe-jobs/{job_id}/sandbox-status"})
    _task_user_id = _check_task_access(_tid, cred)
    _tctx = _task_provider_context(_tid)
    _derived_pid = str(_tctx.get("provider_id") or "")
    _pid = str(body.provider_id or "")
    if _derived_pid:
        if _pid and _pid != _derived_pid:
            log.warning(f"sandbox-status rejected reason=derived_provider_mismatch "
                        f"credential={int(cred.id)} task={_tid} "
                        f"body_provider={_pid} derived={_derived_pid}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "provider_id does not match the task's runtime provider"})
        body.provider_id = _derived_pid
        _pid = _derived_pid
    if _pid and _pid not in _credential_provider_ids(cred):
        log.warning(f"sandbox-status rejected reason=provider_not_bound "
                    f"credential={int(cred.id)} task={_tid} provider={_pid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROVIDER_NOT_BOUND",
            "message": "provider not bound to this credential"})
    if _tctx:
        body.issue_id = str(_tctx.get("issue_id") or "")
        body.repo_key = str(_tctx.get("repo_key") or "")
    return _apply_sandbox_status_write(
        task_id=_tid, body=body, cred=cred, created_by=_task_user_id,
        origin_kind="task", origin_job_id=_tid,
        expected_provider_id=_derived_pid)


@router.post("/probe-jobs/{job_id}/sandbox-status",
             operation_id="runtime_probe_job_sandbox_status",
             summary="Report sandbox lifecycle for a claimed probe job")
def runtime_probe_job_sandbox_status(job_id: str, body: SandboxStatusBody,
                                     cred: CredentialContext = Depends(_require_credential_ctx)):
    _jid = str(job_id or "").strip()
    from src.domains.contracts.sandbox_control import sandbox_probe_job_context
    try:
        _ctx = sandbox_probe_job_context(_jid)
    except Exception as _ctx_e:
        log.warning(f"probe sandbox-status job lookup failed job={_jid}: {_ctx_e}")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
            "message": "probe job not found"})
    if not _ctx:
        log.warning(f"probe sandbox-status rejected reason=job_not_found "
                    f"credential={int(cred.id)} job={_jid or '-'}")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
            "message": "probe job not found"})
    from src.domains.contracts.sandbox_control import sandbox_probe_job_provider
    _fresh = sandbox_probe_job_provider(_jid) or {}
    if not _fresh:
        _evict_probe_job_context(_jid)
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
            "message": "probe job not found"})
    _worker_name = (cred.owner_name or cred.owner_id
                     or f"credential-{cred.id}")
    if not _probe_claim_identity_matches(_fresh, cred.id, _worker_name):
        log.warning(f"probe sandbox-status rejected reason=claim_identity_mismatch "
                    f"credential={int(cred.id)} job={_jid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    _job_pid = str(_fresh.get("provider_id") or _ctx.get("provider_id") or "")
    _bound = _credential_provider_ids(cred)
    if _job_pid not in _bound:
        log.warning(f"probe sandbox-status rejected reason=provider_not_bound "
                    f"credential={int(cred.id)} job={_jid} provider={_job_pid or '-'}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROVIDER_NOT_BOUND",
            "message": "provider not bound to this credential"})
    _body_pid = str(body.provider_id or "")
    if _body_pid and _body_pid != _job_pid:
        log.warning(f"probe sandbox-status rejected reason=provider_mismatch "
                    f"credential={int(cred.id)} job={_jid} provider={_job_pid} "
                    f"body_provider={_body_pid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_PROVIDER_MISMATCH",
            "message": "provider_id does not match this probe job"})
    _job_status = str(_fresh.get("status") or _ctx.get("status") or "")
    if _job_status not in _PROBE_JOB_ACTIVE_STATUS:
        _evict_probe_job_context(_jid)
        log.warning(f"probe sandbox-status rejected reason=job_not_active "
                    f"credential={int(cred.id)} job={_jid} provider={_job_pid} "
                    f"status={_job_status or '-'}")
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "PROBE_JOB_NOT_ACTIVE",
            "message": f"probe job status {_job_status or 'unknown'} cannot write ledger"})
    body.provider_id = _job_pid
    _tpl_ref = str(_ctx.get("template_ref") or "")
    if _tpl_ref:
        body.template_id = _tpl_ref
    _tpl_name = str(_ctx.get("template_name") or "")
    if _tpl_name:
        body.template_name = _tpl_name
    body.issue_id = ""
    body.repo_key = ""
    return _apply_sandbox_status_write(
        task_id="", body=body, cred=cred, created_by=0,
        origin_kind="probe", origin_job_id=_jid, probe=True,
        expected_provider_id=_job_pid)


def _record_lifecycle_event_safely(task_id: str, body, now: str, *, created: bool = False):
    try:
        _record_sandbox_lifecycle_event(task_id, body, now, created=created)
    except Exception as e:
        log.warning(f"sandbox-status lifecycle event record failed: {e}")


def _record_sandbox_lifecycle_event(task_id: str, body, now: str, *, created: bool = False):
    from src.domains.runtime.agents.sandbox.lifecycle_events import (
        lifecycle_event_exists, normalize_event_type, record_sandbox_lifecycle_event)
    if not body.sandbox_id:
        return
    etype = normalize_event_type(body.event_type) if body.event_type else ""
    if not etype:
        state = str(body.state or "").strip().lower()
        if state in ("evicted", "oom_killed", "oomkilled", "host_shutdown"):
            etype = normalize_event_type(state)
        elif created or state in ("creating", "running"):
            etype = "created"
    if not etype:
        return
    if lifecycle_event_exists(sandbox_id=body.sandbox_id, event_type=etype):
        return
    _seq = body.event_seq
    if _seq in (None, ""):
        try:
            rows = _fetch_across_domains(
                "SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1",
                (task_id,), ("runtime",))
            _seq = rows[0][0] if rows and rows[0][0] is not None else ""
        except Exception as e:
            log.warning(f"lifecycle event_seq lookup failed task_id={task_id}: {e}")
            _seq = ""
    _provider_uid = ""
    _provider_id = getattr(body, "provider_id", "") or ""
    if _provider_id:
        try:
            from src.domains.contracts import sandbox_control as _mg_prov
            _provider_uid = _mg_prov.sandbox_provider_uid(_provider_id)
        except Exception as e:
            log.warning(
                f"lifecycle provider_uid lookup failed sandbox_id={body.sandbox_id} "
                f"provider_id={_provider_id}: {e}")
            _provider_uid = ""
    _detail = body.error or ""
    try:
        from src.domains.runtime.engine.payload_guard import redact as _redact_detail
        _detail = _redact_detail(_detail)
    except Exception as e:
        log.warning(
            f"lifecycle event redact failed, detail dropped "
            f"sandbox_id={body.sandbox_id}: {e}")
        _detail = ""
    record_sandbox_lifecycle_event(
        sandbox_id=body.sandbox_id, event_type=etype,
        provider_uid=_provider_uid,
        task_id=task_id, event_seq=_seq, detail=_detail,
        created_at=now)


def _fetch_across_domains(sql: str, params=(), domains=("runtime",)) -> list:
    from src.kernel.bulk_read import reader

    last = None
    for dom in domains:
        try:
            with reader(dom) as c:
                c.execute(sql, params)
                return c.fetchall() or []
        except Exception as e:
            msg = str(e)
            if "1146" not in msg and "doesn't exist" not in msg:
                raise
            last = e
    if last is not None:
        raise last
    return []


def _fetch_across_domains_with_hit(sql: str, params=(), domains=("runtime",)) -> tuple:
    from src.kernel.bulk_read import reader

    last = None
    for dom in domains:
        try:
            with reader(dom) as c:
                c.execute(sql, params)
                rows = c.fetchall() or []
            return rows, dom
        except Exception as e:
            msg = str(e)
            if "1146" not in msg and "doesn't exist" not in msg:
                raise
            last = e
    if last is not None:
        raise last
    return [], (domains[0] if domains else "")


def _mark_sandbox_killed_on_domain(domain: str, sandbox_id: str, now_iso: str) -> int:
    from src.kernel import session_manager as _sm

    _sql = ("UPDATE grape_t_cloud_sandboxes SET state='killed', last_refresh_at=? "
            "WHERE sandbox_id=?")
    conn = None
    try:
        from src.kernel import db_registry as _dbreg
        conn = _dbreg.new_connection(domain, autocommit=True)
    except Exception:
        conn = None

    def _rowcount(cur) -> int:
        try:
            return int(cur.rowcount)
        except Exception:
            return 0

    if conn is not None:
        c = None
        try:
            c = conn.cursor()
            c.execute(_sql, (now_iso, sandbox_id))
            return _rowcount(c)
        except Exception as e:
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    with _sm.db_lock:
        c = _sm.db.cursor()
        try:
            c.execute(_sql, (now_iso, sandbox_id))
            _sm.db.commit()
            return _rowcount(c)
        except Exception as e:
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            try:
                c.close()
            except Exception:
                pass


def _mark_sandbox_kill_failed_on_domain(domain: str, sandbox_id: str, now_iso: str,
                                        error: str = "") -> int:
    from src.kernel import session_manager as _sm

    _sql = ("UPDATE grape_t_cloud_sandboxes SET state='kill_failed', last_refresh_at=?, "
            "kill_attempts=COALESCE(kill_attempts,0)+1, "
            "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END "
            "WHERE sandbox_id=?")
    conn = None
    try:
        from src.kernel import db_registry as _dbreg

        conn = _dbreg.new_connection(domain, autocommit=True)
    except Exception:
        conn = None

    def _rowcount(cur) -> int:
        try:
            return int(cur.rowcount)
        except Exception:
            return 0

    def _args():
        _e = (error or "")[:200]
        return (now_iso, _e, _e, sandbox_id)

    if conn is not None:
        c = None
        try:
            c = conn.cursor()
            c.execute(_sql, _args())
            return _rowcount(c)
        except Exception as e:
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    with _sm.db_lock:
        c = _sm.db.cursor()
        try:
            c.execute(_sql, _args())
            _sm.db.commit()
            return _rowcount(c)
        except Exception as e:
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            try:
                c.close()
            except Exception:
                pass


def _write_kill_failed_runtime_only(sandbox_id: str, now_iso: str, error: str = "") -> int:
    try:
        return _mark_sandbox_kill_failed_on_domain("runtime", sandbox_id, now_iso, error)
    except Exception as _e:
        log.warning(f"kill_failed writeback on runtime failed for {sandbox_id}: {_e}")
        return 0


def _is_platform_admin_user(user: dict) -> bool:
    try:
        from src.domains.mgmt import public as _mg_pa
        return _mg_pa.is_platform_admin_user(user)
    except ImportError as _e:
        log.warning(f"platform admin check unavailable: {_e}")
        return False


def _cloud_sandbox_visible_repo_keys(user: dict):
    if _is_platform_admin_user(user):
        return None
    uid = str((user or {}).get("id") or "")
    if not uid:
        return []
    try:
        from src.domains.mgmt.public import get_managed_repos
        repos = get_managed_repos(uid) or []
    except Exception as _e:
        log.warning(f"cloud-sandboxes: managed_repos read failed user={uid}: {_e}")
        return []
    keys = set()
    for r in repos:
        k = str((r or {}).get("repo_key") or "")
        if k:
            keys.add(k)
            if ":" in k:
                keys.add(k.split(":", 1)[1])
    return sorted(keys)


def _user_may_manage_provider(user: dict, provider_id: str) -> bool:
    if _is_platform_admin_user(user):
        return True
    _pid = str(provider_id or "")
    if not _pid:
        return False
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_owner_context
        _owner = sandbox_provider_owner_context(_pid) or {}
    except Exception as _e:
        log.warning(f"kill cloud sandbox: provider owner lookup failed provider={_pid}: {_e}")
        return False
    _rid = int(_owner.get("runtime_credential_id") or 0)
    _username = str((user or {}).get("username") or "")
    if _rid:
        _ctx = _credential_owner_contexts([_rid]).get(_rid) or {}
        return bool(_username) and str(_ctx.get("owner_name") or "") == _username
    _updated_by = str(_owner.get("updated_by") or "")
    return bool(_updated_by) and _updated_by == _username


@router.get("/cloud-sandboxes", operation_id="runtime_cloud_sandboxes", summary="List cloud sandboxes",
            description="Lists all cloud sandboxes with state, provider, kill_attempts. Supports pagination, search, and filtering.")
def runtime_list_cloud_sandboxes(
    repo_key: str = "",
    provider: str = "",
    provider_id: str = "",
    state: str = "",
    q: str = "",
    page: int = 1,
    page_size: int = 20,
    user: dict = Depends(require_no_session_token),
):
    from src.api.deps import check_repo_access


    extra_conditions = []
    extra_params = []
    q = (q or "").strip()
    if q:
        if q.startswith("t_"):
            extra_conditions.append("s.task_id = ?")
            extra_params.append(q)
        else:
            _q_rows = _fetch_across_domains("SELECT id FROM agent_tasks WHERE event_seq=?",
                                            (q,), ("runtime",))
            _q_task_ids = [r[0] for r in _q_rows if r[0]]
            if not _q_task_ids:
                return {"total": 0, "page": page, "page_size": page_size, "sandboxes": []}
            extra_conditions.append("s.task_id IN (" + ",".join(["?"] * len(_q_task_ids)) + ")")
            extra_params.extend(_q_task_ids)
    if provider:
        extra_conditions.append("s.provider=?")
        extra_params.append(provider)
    if provider_id:
        extra_conditions.append("s.provider_id=?")
        extra_params.append(provider_id)
    if state:
        extra_conditions.append("s.state=?")
        extra_params.append(state)
    if not repo_key:
        _visible = _cloud_sandbox_visible_repo_keys(user)
        if _visible is not None:
            if not _visible:
                return {"total": 0, "page": page, "page_size": page_size, "sandboxes": []}
            extra_conditions.append(
                "s.repo_key IN (" + ",".join(["?"] * len(_visible)) + ")")
            extra_params.extend(_visible)
    extra_where = (" AND " + " AND ".join(extra_conditions)) if extra_conditions else ""
    _domains = ("runtime",)
    _sel = (
        "SELECT s.sandbox_id, s.issue_id, s.repo_key, s.provider, s.provider_id, s.state, "
        "s.agent_installed, s.kill_attempts, s.created_at, s.last_refresh_at, "
        "s.task_id, s.created_by, NULL, "
        "s.template_id, s.template_name, s.engine_type, s.last_error, "
        "NULL, s.desired_state, s.observed_at, s.worker_id, "
        "s.generation "
        "FROM grape_t_cloud_sandboxes s "
    )
    offset = (page - 1) * page_size
    if repo_key:
        check_repo_access(user, repo_key)
        params = [repo_key] + extra_params
        total = _fetch_across_domains(
            "SELECT COUNT(*) FROM grape_t_cloud_sandboxes s WHERE s.repo_key=?" + extra_where,
            tuple(params), _domains)[0][0]
        _rows = _fetch_across_domains(
            _sel + "WHERE s.repo_key=?" + extra_where + " ORDER BY s.created_at DESC LIMIT ? OFFSET ?",
            tuple(params + [page_size, offset]), _domains)
    else:
        _where = (" WHERE " + " AND ".join(extra_conditions)) if extra_conditions else ""
        total = _fetch_across_domains(
            "SELECT COUNT(*) FROM grape_t_cloud_sandboxes s" + _where,
            tuple(extra_params), _domains)[0][0]
        _rows = _fetch_across_domains(
            _sel + _where + " ORDER BY s.created_at DESC LIMIT ? OFFSET ?",
            tuple(extra_params + [page_size, offset]), _domains)

    _task_ids = [r[10] for r in _rows if r[10]]
    _cred_ids = [r[17] for r in _rows if r[17]]
    _t_map: dict = {}
    _cr_map: dict = {}
    if _task_ids:
        for _r in _fetch_across_domains(
                "SELECT t.id, t.event_seq, ar.name, ar.runtime_info "
                "FROM agent_tasks t LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id "
                "WHERE t.id IN (" + ",".join(["?"] * len(_task_ids)) + ")",
                tuple(_task_ids), ("runtime",)):
            _t_map[_r[0]] = {"event_seq": _r[1], "name": _r[2], "runtime_info": _r[3]}
    if _cred_ids:
        for _r in _fetch_across_domains(
                "SELECT id, name FROM runtime_credentials WHERE id IN ("
                + ",".join(["?"] * len(_cred_ids)) + ")",
                tuple(_cred_ids), ("runtime",)):
            _cr_map[_r[0]] = _r[1] or ""
    _u_map: dict = {}
    _pcred_map: dict = {}
    _owner_ids = [r[11] for r in _rows if r[11]]
    _prov_ids = [r[4] for r in _rows if r[4]]
    if _owner_ids or _prov_ids:
        from src.domains.mgmt import public as _mg_sb
        if _owner_ids:
            _u_map = _mg_sb.usernames_by_ids(_owner_ids)
        if _prov_ids:
            from src.domains.contracts.sandbox_control import                 sandbox_provider_credential_ids as _sc_pcids
            _pcred_map = _sc_pcids(_prov_ids)

    def _p_ri(_raw):
        try:
            import json as _j
            _d = _j.loads(_raw or "{}")
            return _d if isinstance(_d, dict) else {}
        except Exception:
            return {}

    sandboxes = []
    for r in _rows:
        _t = _t_map.get(r[10]) or {}
        _ri = _p_ri(_t.get("runtime_info"))
        _ar_name = _t.get("name") or ""
        sandboxes.append({
            "sandbox_id": r[0], "issue_id": r[1], "repo_key": r[2],
            "provider": _cr_map.get(_pcred_map.get(r[4]) or r[17]) or r[3],
            "provider_id": r[4], "state": r[5], "agent_installed": bool(r[6]),
            "kill_attempts": r[7], "created_at": r[8], "last_refresh_at": r[9],
            "task_id": r[10], "created_by": r[11],
            "owner_name": (_u_map.get(r[11]) if _u_map else None) or r[12] or "",
            "event_seq": _t.get("event_seq"),
            "engine": ((r[15] or _ri.get("engine_type", "") or _ar_name.split(":")[0])
                       or _ar_name.split(":")[0]),
            "template_id": (r[13] or _ri.get("template_id", "")),
            "template_name": (r[14] or _ri.get("template_name", "")),
            "last_error": (r[16] or ""),
            "desired_state": (r[18] or ""),
            "observed_state": (r[5] or ""),
            "observed_at": (r[19] or ""),
            "worker_id": (r[20] or ""),
            "generation": int(r[21] or 0),
        })

    from src.domains.runtime.public import sandbox_freshness
    for _sb in sandboxes:
        _sb["freshness"] = sandbox_freshness(_sb.get("observed_at") or "")
    return {"total": total, "page": page, "page_size": page_size, "sandboxes": sandboxes}


@router.get("/sandbox-lifecycle-events", operation_id="runtime_sandbox_lifecycle_events",
            summary="List sandbox lifecycle events",
            description="Lists provider lifecycle events (created/evicted/oom_killed/"
                        "host_shutdown) by sandbox_id or task_id, with sandbox_id→task_id reverse lookup.")
def runtime_sandbox_lifecycle_events(
    sandbox_id: str = "",
    task_id: str = "",
    event_type: str = "",
    limit: int | None = None,
    user: dict = Depends(get_current_user_or_api_key),
):
    from src.api.deps import check_repo_access
    from src.domains.runtime.agents.sandbox.lifecycle_events import (
        query_sandbox_lifecycle_events)

    sandbox_id = (sandbox_id or "").strip()
    task_id = (task_id or "").strip()
    if not sandbox_id and not task_id:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "sandbox_id or task_id is required"})
    sandbox_owned = False
    if sandbox_id:
        rows = _fetch_across_domains(
            "SELECT repo_key FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
            (sandbox_id,), ("runtime",))
        repo_key = rows[0][0] if rows and rows[0][0] else ""
        if repo_key:
            check_repo_access(user, repo_key)
            sandbox_owned = True
        elif not task_id:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "sandbox not found"})
    if task_id:
        rows = _fetch_across_domains(
            "SELECT repo_key FROM agent_tasks WHERE id=? LIMIT 1", (task_id,), ("runtime",))
        if not rows or not rows[0][0]:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "task not found"})
        check_repo_access(user, rows[0][0])
    events = query_sandbox_lifecycle_events(
        sandbox_id=sandbox_id, task_id=("" if sandbox_owned else task_id),
        event_type=event_type, limit=limit)
    return {"total": len(events), "events": events}


@router.delete("/cloud-sandboxes/{sandbox_id}", operation_id="runtime_cloud_sandbox_kill",
               summary="Kill cloud sandbox",
               description=("Kill a cloud sandbox by sandbox_id. Terminal sandbox "
                            "states return 200 already_killed; kill_failed returns "
                            "200 kill_pending (retry in progress); orphaned rows "
                            "return 409 not_killable (no live sandbox to kill)."),
               responses={200: {"description": "killed / already_killed / kill_pending"},
                           409: {"description": "not_killable: sandbox row is orphaned, nothing to kill"}})
@audited
def runtime_kill_cloud_sandbox(
        sandbox_id: str,
        user: dict = Depends(require_no_session_token_or_admin)):
    from src.api.deps import check_repo_write_access
    _kill_rows, _hit_domain = _fetch_across_domains_with_hit(
        "SELECT provider, state, repo_key, provider_id "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,), ("runtime",))
    row = _kill_rows[0] if _kill_rows else None
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "sandbox not found"})
    _platform_key = ""
    if row[3]:
        try:
            from src.domains.contracts import sandbox_control as _mg_plat
            _platform_key = _mg_plat.sandbox_provider_platform(row[3])
        except Exception as _e:
            log.warning(f"kill cloud sandbox: platform lookup failed ({_e})")
    provider_name, state, sandbox_repo_key = _platform_key or row[0], row[1], row[2] or ""
    if sandbox_repo_key:
        check_repo_write_access(user, sandbox_repo_key, "repo.task.cancel")
    elif not _is_platform_admin_user(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "SANDBOX_KILL_FORBIDDEN",
            "message": "sandbox has no repo_key; only platform admin may kill it"})
    if not _user_may_manage_provider(user, str(row[3] or "")):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "SANDBOX_PROVIDER_NOT_OWNED",
            "message": "only the provider owner may kill this sandbox"})

    def _log_kill_event(status: str, extra: "dict | None" = None):
        _ev = {"sandbox_id": sandbox_id, "status": status, "state": state,
               "actor": str(user.get("id", ""))}
        if extra:
            _ev.update(extra)
        log.info("sandbox_kill_event: " + json.dumps(_ev, ensure_ascii=False))

    if state in ABNORMAL_TERMINAL_SANDBOX_STATES:
        _log_kill_event("already_killed")
        return {"status": "already_killed", "state": state}
    if state in KILL_RETRY_SANDBOX_STATES:
        _log_kill_event("kill_pending")
        return {
            "status": "kill_pending",
            "state": state,
            "message": "previous kill attempt failed; retry is owned by the sandbox orphan sweep",
        }
    if state == "orphaned":
        _log_kill_event("not_killable", {"reason": "provider credential revoked"})
        raise HTTPException(status_code=409, detail={
            "code": 409, "status": "not_killable", "state": state,
            "message": "provider credential revoked; platform sandbox cleanup is manual",
            "reconciliation": "grape_t_cloud_sandboxes row preserved as orphaned",
        })
    try:
        from src.domains.mgmt.public import (
            get_sandbox_worker_job as _get_kill_job,
            run_sandbox_worker_job as _run_kill_job,
        )
        _kr = _run_kill_job(str(row[3] or ""), "kill_sandbox",
                            created_by=str(user.get("username") or ""),
                            timeout_sec=120,
                            payload={"sandbox_id": sandbox_id})
        if not _kr.get("ok"):
            _kj = _get_kill_job(str(_kr.get("job_id") or "")) or {}
            if str(_kj.get("status") or "") == "queued":
                raise HTTPException(status_code=409, detail={
                    "code": 409, "error_code": "NO_SANDBOX_EXECUTOR",
                    "message": "no online Worker can execute kill_sandbox for this provider; "
                               "the job stays queued until a Worker claims it"})
            raise HTTPException(status_code=503, detail={
                "code": 503,
                "message": _kr.get("error") or "worker kill job failed; worker update required"})
        _kres = _kr.get("result") or {}
        success = str(_kres.get("status") or "") == "killed"
        _provider_label = str(_kres.get("provider") or provider_name or "")
        if success:
            _now_iso = datetime.now(timezone.utc).isoformat()
            try:
                _updated = _mark_sandbox_killed_on_domain("runtime", sandbox_id, _now_iso)
            except Exception as _e:
                _updated = 0
                log.warning(f"kill writeback to runtime failed for {sandbox_id}: {_e}")
            if not _updated:
                _log_kill_event("killed_ledger_writeback_failed",
                                {"provider": _provider_label})
                _msg = (f"worker killed sandbox {sandbox_id} but ledger row "
                        f"update failed in runtime domain")
                raise HTTPException(status_code=500, detail={"code": 500, "message": _msg})
            _log_kill_event("killed", {"provider": _provider_label})
            return {"status": "killed"}
        _now_fail = datetime.now(timezone.utc)
        _written = _write_kill_failed_runtime_only(
            sandbox_id, _now_fail.isoformat(),
            error="worker kill_sandbox job returned failure")
        if not _written:
            log.warning(f"kill_failed writeback missed ledger row for {sandbox_id} "
                        f"(runtime domain)")
        _log_kill_event("kill_failed", {"kill_attempts_updated": bool(_written)})
        return {"status": "kill_failed",
                "kill_attempts_updated": bool(_written)}
    except HTTPException:
        raise
    except Exception as e:
        _log_kill_event("kill_error", {"error": str(e)[:200]})
        log.warning(f"kill cloud sandbox {sandbox_id} failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})


@router.post("/tasks/{task_id}/proxy-token")
@audited
def runtime_issue_proxy_token(task_id: str, cred: CredentialContext = Depends(_require_credential_ctx)):
    _check_task_access(task_id, cred)
    try:
        from src.domains.runtime.agents.sandbox.token import issue_proxy_token, TokenIssueError
        task = service.get_task(task_id)
        _backend = "opencode"
        if task:
            _rn = task.get("runtime_name") or ""
            if _rn:
                from src.domains.runtime.engine.agent import _backend_for_engine
                _backend = _backend_for_engine(_rn) or "opencode"
        token = issue_proxy_token(task_id, _backend)
        return {"token": token}
    except Exception as e:
        log.warning(f"proxy-token issue failed: {e}")
        return {"token": "", "error": str(e)}


@router.delete("/tasks/{task_id}/proxy-token")
@audited
def runtime_revoke_proxy_token(task_id: str, cred: CredentialContext = Depends(_require_credential_ctx)):
    _check_task_access(task_id, cred)
    try:
        from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
        revoke_proxy_token(task_id)
        return {"status": "ok"}
    except Exception as e:
        log.warning(f"proxy-token revoke failed: {e}")
        return {"status": "error", "detail": str(e)}


_PROBE_CLAIM_GATE: dict = {}
_PROBE_CLAIM_GATE_LOCK = __import__("threading").Lock()


@router.post("/probe-jobs/claim", operation_id="runtime_probe_job_claim",
             summary="Claim one queued template probe job for this worker")
def runtime_claim_probe_job(body: dict | None = None,
                            cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import (
        claim_sandbox_probe_job,
        has_pending_sandbox_worker_jobs,
        queued_sandbox_worker_job_types,
        sandbox_provider_ids_by_credential,
    )
    from src.kernel.worker_job_contract import claim_reason, claim_request_options
    import os
    from src.domains.contracts.sandbox_control import acquire_probe_claim_slot
    _opts = claim_request_options(body)
    if isinstance(body, dict) and any(
            key in body for key in ("capabilities", "job_types", "worker_version")):
        try:
            from src.domains.runtime.public import persist_worker_capabilities
            persist_worker_capabilities(
                int(cred.id),
                body.get("capabilities") if "capabilities" in body else body.get("job_types"),
                _opts["worker_version"])
        except Exception as _cap_e:
            log.warning(f"probe claim: capability persist skipped "
                        f"credential={cred.id}: {_cap_e}")
    try:
        _interval = max(0.0, float(os.environ.get("PROBE_CLAIM_MIN_INTERVAL_SEC", "2") or "2"))
    except Exception:
        _interval = 2.0
    _slot = acquire_probe_claim_slot(cred.id, _interval)
    if not _slot.get("allowed"):
        return {"job": None, "jobs": [], "rate_limited": True,
                "retry_after": int(_slot.get("retry_after") or 2)}
    provider_ids = sandbox_provider_ids_by_credential(cred.id)
    if not provider_ids:
        return {"job": None, "jobs": [], "reason": "NO_PROVIDER_BOUND"}
    if not has_pending_sandbox_worker_jobs(provider_ids):
        return {"job": None, "jobs": [], "reason": "NO_QUEUED_JOB",
                "executor": "worker", "limit": _opts["limit"],
                "timeout_s": _opts["lease_seconds"]}
    try:
        from src.domains.runtime.public import sandbox_provider_capacity_snapshot
        _reserve = max(0, int(os.environ.get("PROBE_CAPACITY_RESERVE", "1") or "1"))
        _snap = sandbox_provider_capacity_snapshot(provider_ids) or []
        _room = []
        for _p in _snap:
            _max = int(_p.get("max") or 0)
            _active = int(_p.get("active") or 0)
            if _max <= 0 or _active < max(1, _max - _reserve):
                _room.append(str(_p.get("provider_id") or ""))
        if _snap:
            provider_ids = [x for x in provider_ids if x in _room] or provider_ids[:0]
    except Exception as _cap_err:
        log.warning(f"probe claim capacity check skipped: {_cap_err}")
    if not provider_ids:
        return {"job": None, "jobs": [], "reason": "NO_CAPACITY"}
    worker_name = (_opts["worker_name"] or cred.owner_name or cred.owner_id
                   or f"credential-{cred.id}")
    _allowed = _opts["allowed_job_types"]
    if not _allowed:
        log.warning(f"worker claim has no permitted job_type: credential={int(cred.id)} "
                    f"reason={_opts['capability_reason'] or 'NO_CAPABLE_JOB'}")
        return {"job": None, "jobs": [], "executor": "worker",
                "reason": _opts["capability_reason"] or "NO_CAPABLE_JOB",
                "allowed_job_types": [], "limit": _opts["limit"],
                "timeout_s": _opts["lease_seconds"]}
    jobs = claim_sandbox_probe_job(
        provider_ids, worker_name=worker_name,
        worker_version=_opts["worker_version"], platforms=_opts["platforms"],
        credential_id=int(cred.id), capabilities=_opts["capabilities"],
        limit=_opts["limit"], lease_seconds=_opts["lease_seconds"])
    _reason = claim_reason(queued_sandbox_worker_job_types(provider_ids),
                           _allowed, _opts["capability_reason"]) if not jobs else ""
    _out = {"job": (jobs[0] if jobs else None), "jobs": jobs,
            "executor": "worker", "limit": _opts["limit"],
            "timeout_s": _opts["lease_seconds"],
            "allowed_job_types": _allowed}
    if _reason:
        _out["reason"] = _reason
    return _out


@router.post("/probe-jobs/{job_id}/heartbeat", operation_id="runtime_probe_job_heartbeat",
             summary="Renew a running template probe lease")
def runtime_heartbeat_probe_job(job_id: str, body: dict | None = None,
                                cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import (renew_sandbox_probe_job,
                                                       sandbox_probe_job_provider,
                                                       sandbox_provider_ids_by_credential)
    job = sandbox_probe_job_provider(job_id)
    if not job:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "probe job not found"})
    if str(job.get("provider_id") or "") not in sandbox_provider_ids_by_credential(cred.id):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "provider not bound to this worker"})
    worker_name = (str((body or {}).get("worker_name") or "").strip()[:191]
                   or cred.owner_name or cred.owner_id or f"credential-{cred.id}")
    if not _probe_claim_identity_matches(job, cred.id, worker_name):
        log.warning(f"probe heartbeat denied reason=claim_identity_mismatch "
                    f"credential={int(cred.id)} job={job_id}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    from src.kernel.worker_job_contract import worker_claim_lease_seconds
    result = renew_sandbox_probe_job(
        job_id, worker_name=worker_name, credential_id=int(cred.id),
        lease_seconds=worker_claim_lease_seconds((body or {}).get("timeout_s")))
    if not result:
        raise HTTPException(status_code=409, detail={"code": 409, "message": "probe job is not running for this worker"})
    return result


@router.post("/probe-jobs/{job_id}/result", operation_id="runtime_probe_job_result",
             summary="Report a claimed template probe result")
def runtime_report_probe_job(job_id: str, body: dict,
                             cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import (report_sandbox_probe_job,
                                                       sandbox_probe_job_provider,
                                                       sandbox_provider_ids_by_credential)
    job = sandbox_probe_job_provider(job_id)
    if not job:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "probe job not found"})
    allowed = sandbox_provider_ids_by_credential(cred.id)
    if str(job.get("provider_id") or "") not in allowed:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "provider not bound to this worker"})
    _body = body or {}
    _engines = _body.get("engines") or []
    if not isinstance(_engines, list) or len(_engines) > 64:
        raise HTTPException(status_code=422, detail={"code": 422, "message": "invalid engines"})
    worker_name = (str(_body.get("worker_name") or "").strip()[:191]
                   or cred.owner_name or cred.owner_id or f"credential-{cred.id}")
    if not _probe_claim_identity_matches(job, cred.id, worker_name):
        log.warning(f"probe result denied reason=claim_identity_mismatch "
                    f"credential={int(cred.id)} job={job_id}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    try:
        result = report_sandbox_probe_job(
            job_id, worker_name=worker_name, credential_id=int(cred.id),
            status=(body or {}).get("status") or "failed",
            engines=_engines,
            error=str(_body.get("error") or "")[:512],
            result=_body.get("result") if isinstance(_body.get("result"), dict) else {})
    except PermissionError:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    if not result:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "probe job not found"})
    _terminal = str(result.get("status") or "") in ("succeeded", "failed", "cancelled")
    if not _terminal:
        try:
            _terminal = str((sandbox_probe_job_provider(job_id) or {}).get("status") or "") \
                in ("succeeded", "failed", "cancelled")
        except Exception:
            _terminal = False
    if _terminal:
        _evict_probe_job_context(job_id)
    return result


def _sandbox_provider_owner_contexts(provider_ids) -> dict:
    _ids = [str(x) for x in (provider_ids or []) if x]
    if not _ids:
        return {}
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_owner_contexts
        return sandbox_provider_owner_contexts(_ids) or {}
    except Exception as _e:
        log.warning(f"sandbox provider owner lookup failed: {_e}")
        return {}


def _credential_owner_contexts(cred_ids) -> dict:
    _ids = sorted({int(x) for x in (cred_ids or []) if int(x or 0) > 0})
    if not _ids:
        return {}
    from src.kernel.bulk_read import reader
    _ph = ",".join("?" * len(_ids))
    with reader() as c:
        c.execute(f"SELECT id, owner_name, org_id FROM runtime_credentials "
                  f"WHERE id IN ({_ph})", tuple(_ids))
        _rows = c.fetchall()
    return {int(r[0]): {"owner_name": str(r[1] or ""), "org_id": str(r[2] or "")}
            for r in _rows}


def _same_credential_owner(a: dict, b: dict) -> bool:
    if not a or not b:
        return False
    _an, _bn = str(a.get("owner_name") or ""), str(b.get("owner_name") or "")
    return bool(_an) and _an == _bn and str(a.get("org_id") or "") == str(b.get("org_id") or "")


def _provider_config_allowed(cred_id: int, caller: dict, owner: dict, primary: dict) -> bool:
    _rid = int((owner or {}).get("runtime_credential_id") or 0)
    if _rid and _rid == int(cred_id):
        return True
    if _rid:
        return _same_credential_owner((primary or {}).get(_rid), caller)
    _updated_by = str((owner or {}).get("updated_by") or "")
    return bool(_updated_by) and _updated_by == str((caller or {}).get("owner_name") or "")


def _provider_primary_credential(pid: str) -> dict:
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_owner_context
        return sandbox_provider_owner_context(str(pid)) or {}
    except Exception as _e:
        log.warning(f"provider ownership lookup failed provider={pid}: {_e}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "PROVIDER_OWNER_UNAVAILABLE",
            "message": "provider ownership lookup unavailable"}) from _e


def _may_rotate_provider_connection(credential_id: int, owner_ctx: dict,
                                    owner_name: str) -> bool:
    _rid = int((owner_ctx or {}).get("runtime_credential_id") or 0)
    if _rid:
        return _rid == int(credential_id)
    _updated_by = str((owner_ctx or {}).get("updated_by") or "")
    return bool(_updated_by) and _updated_by == str(owner_name or "")


@router.get("/provider-configs", operation_id="runtime_provider_configs",
            summary="Dispatch provider configs to cloud_worker",
            description="Returns provider configs with decrypted api_key, scoped to the credential's own providers only. rta_ token can only see providers bound to itself (runtime_credential_id=cred id). v3: returns {providers: [...]} by provider_id.")
def runtime_provider_configs(cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.kernel.crypto import decrypt
    providers = []
    from src.domains.contracts import sandbox_control as _mg_pv
    from src.kernel.bulk_read import reader
    _prov_rows = _mg_pv.sandbox_providers_by_credential(cred.id)
    with reader() as c:
        c.execute("SELECT name, scope, credential_uid, owner_name, org_id "
                  "FROM runtime_credentials WHERE id=?", (cred.id,))
        _rc_row = c.fetchone() or ("", "", "", "", "")
    _rc_name, _rc_scope, _rc_uid = _rc_row[0] or "", _rc_row[1] or "", _rc_row[2] or ""
    _rc_owner, _rc_org = _rc_row[3] or "", _rc_row[4] or ""
    _owners = _sandbox_provider_owner_contexts([p_[0] for p_ in _prov_rows])
    _primary_ctx = _credential_owner_contexts(
        [(_owners.get(str(p_[0])) or {}).get("runtime_credential_id") for p_ in _prov_rows])
    _caller_ctx = {"owner_name": _rc_owner, "org_id": _rc_org}
    rows = []
    for p_ in _prov_rows:
        _owner = _owners.get(str(p_[0])) or {}
        if not _provider_config_allowed(int(cred.id), _caller_ctx, _owner, _primary_ctx):
            log.warning(f"provider-configs denied provider={p_[0]} credential={int(cred.id)} "
                        f"reason=owner_mismatch")
            continue
        rows.append((p_[0], _rc_name, p_[1], p_[2], p_[3], p_[4], p_[5],
                     _rc_scope, _rc_uid))
    for pid, name, platform, endpoint, api_key_enc, extra_json, max_sandboxes, credential_scope, _cred_uid in rows:
        try:
            extra = json.loads(extra_json) if extra_json else {}
            api_key = decrypt(api_key_enc) if api_key_enc else ""
            providers.append({
                "id": pid,
                "name": name or platform or "",
                "platform": platform or "",
                "endpoint": endpoint,
                "api_key": api_key,
                "extra_config": extra,
                "max_sandboxes": max_sandboxes or 10,
                "credential_scope": credential_scope or "",
                "credential_uid": _cred_uid or "",
            })
        except Exception as e:
            log.warning(f"provider-configs: parse failed for id={pid}: {e}")
    return {"providers": providers}


def _recent_capacity_rejections(provider_id: str) -> dict:
    try:
        from src.domains.runtime.engine import sandbox_capacity as _sc
        _r = _sc.recent_rejections(provider_id) or {}
        return {"recent": int(_r.get("recent") or 0),
                "window_sec": float(_r.get("window_sec") or 0)}
    except Exception:
        return {"recent": 0, "window_sec": 0}


def _recent_capacity_rejections_read(provider_id: str) -> dict:
    _r = _recent_capacity_rejections(provider_id) or {}
    return {"recent_capacity_rejections": int(_r.get("recent") or 0),
            "reject_window_sec": float(_r.get("window_sec") or 0)}


@router.get("/provider-configs/{provider_id}/active-sandboxes",
            operation_id="runtime_provider_active_sandboxes",
            summary="Get active sandbox count for a provider",
            description="Returns active_count and max_sandboxes for throttling. System-scope credential only.")
def runtime_provider_active_sandboxes(provider_id: str, task_id: str = "",
                                      cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import (sandbox_provider_capacity_config,
                                                       sandbox_provider_owned_by)

    if not sandbox_provider_owned_by(provider_id, cred.id):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "provider not bound to this credential"})
    cfg = sandbox_provider_capacity_config(provider_id)
    max_sandboxes = int(cfg.get("max") or 0)

    active_count = 0
    inflight = 0
    try:
        from src.domains.runtime import public as _rt_active
        _has_task_id = bool(str(task_id or "").strip())
        _excl = [task_id] if _has_task_id else []
        if _has_task_id:
            active_count = int(_rt_active.cloud_sandboxes_capacity_count(
                [provider_id], exclude_task_ids=_excl) or 0)
        else:
            active_count = int(_rt_active.cloud_sandboxes_active_count(
                [provider_id]) or 0)
        inflight = int(_rt_active.cloud_sandbox_inflight_claims(
            [provider_id], exclude_task_ids=_excl) or 0)
    except Exception as _ae:
        log.warning(f"active-sandboxes count failed for provider {provider_id}: {_ae}")
        active_count = 0
        inflight = 0
    return {"active_count": active_count, "max_sandboxes": max_sandboxes,
            "at_capacity": bool(cfg.get("configured") and cfg.get("enabled")
                                and max_sandboxes > 0 and active_count >= max_sandboxes),
            "configured": bool(cfg.get("configured")),
            "enabled": bool(cfg.get("enabled")),
            "inflight_claims": int(inflight),
            "excluded_task_id": str(task_id or ""),
            **_recent_capacity_rejections_read(provider_id)}


@router.get("/cloud-runtimes", operation_id="runtime_cloud_runtimes",
            summary="List existing cloud runtimes for this credential",
            description="Returns cloud runtimes for _refresh_templates orphan detection. System-scope credential only.")
def runtime_cloud_runtimes(cred: CredentialContext = Depends(_require_credential_ctx)):
    runtimes = []
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute(
            "SELECT name, version, healthy, installed, cli_path, provider, runtime_type, runtime_info "
            "FROM agent_runtimes WHERE credential_id=? AND runtime_type='cloud'",
            (cred.id,))
        for row in c.fetchall():
            runtimes.append({
                "name": row[0] or "", "version": row[1] or "", "healthy": bool(row[2]),
                "installed": bool(row[3]), "cli_path": row[4] or "",
                "provider": row[5] or "", "runtime_type": row[6] or "cloud",
                "runtime_info": row[7] or "{}",
            })
    return {"runtimes": runtimes}


@router.get("/whitelist", operation_id="runtime_whitelist",
            summary="Dispatch sandbox whitelist domains to worker",
            description="Returns the distinct sandbox whitelist domains owned by mgmt (via mgmt.public). Worker uses this to build NetworkProxy whitelist.")
def runtime_whitelist(cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.mgmt import public as _mg_wl
    domains = [d for d in _mg_wl.engine_sandbox_whitelist_domains("*") if d]
    return {"domains": domains}


@router.get("/sandbox-paths", operation_id="runtime_sandbox_paths",
            summary="Dispatch sandbox paths to worker",
            description="Returns grape_t_engine_sandbox_paths for a given backend_name. Worker uses this to build bwrap mount paths.")
def runtime_sandbox_paths(backend_name: str = "",
                          cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.mgmt import public as _mg_paths
    paths = [{"path": p, "access": a} for p, a in _mg_paths.engine_sandbox_paths_of(backend_name)]
    return {"paths": paths}


@router.get("/skill-egress", operation_id="runtime_skill_egress",
            summary="Dispatch skill egress policy to worker",
            description="Returns content_hash + admin_policy + admin_exceptions for a skill. Worker uses this for PolicyEngine.")
def runtime_skill_egress(skill_name: str = "", skill_id: int = 0,
                         cred: CredentialContext = Depends(_require_credential_ctx)):
    result = {"content_hash": "", "admin_policy": "", "admin_exceptions": []}
    from src.kernel.bulk_read import reader
    with reader() as c:
        if skill_id:
            try:
                c.execute("SELECT content_hash_package FROM skill WHERE id=? AND is_active=1", (int(skill_id),))
                row = c.fetchone()
                if row:
                    result["content_hash"] = row[0] or ""
            except Exception:
                pass
        if skill_name:
            try:
                from src.domains.mgmt import public as _mg_eg
                _pol = _mg_eg.egress_policy_for_skill(skill_name) or _mg_eg.egress_policy_global()
                if _pol:
                    result["admin_policy"] = _pol
            except Exception:
                pass
        try:
            from src.domains.mgmt import public as _mg_exc
            for row in _mg_exc.egress_admin_exceptions():
                result["admin_exceptions"].append({
                    "host": row[0], "host_type": row[1], "ports": row[2],
                    "methods": row[3], "scope": row[4], "scope_target": row[5],
                    "skill_digest": row[6],
                })
        except Exception:
            pass
    return result


@router.get("/admin/sandbox/engines", operation_id="runtime_sandbox_engines",
            summary="查询引擎维度沙箱开关")
def get_engine_sandbox_config(user: dict = Depends(require_no_session_token_or_admin)):
    if not _is_platform_admin_user(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "ADMIN_ONLY",
            "message": "admin only"})
    _global_on = True
    _engines = []
    try:
        from src.domains.mgmt import public as _mg_tg
        for _et, _on in _mg_tg.engine_sandbox_toggles():
            if _et == "global":
                _global_on = bool(_on)
            else:
                _engines.append({"engine_type": _et, "sandbox_on": bool(_on)})
    except Exception:
        try:
            from src.domains.runtime.agents.sandbox.config_sync import sandbox_enabled_for
            _global_on = bool(sandbox_enabled_for(""))
        except Exception:
            _global_on = True
    return {"global_sandbox_on": _global_on, "engines": _engines}



class SandboxProviderReportBody(BaseModel):
    platform: str = ""
    endpoint: str = ""
    api_key: str = ""
    ssl_cert: str = ""
    device_name: str = ""
    templates: list = []
    template_engines: list = []


@router.post("/sandbox-provider-report", operation_id="runtime_sandbox_provider_report",
             summary="Sandbox worker reports platform info (endpoint/SSL/templates)")
@audited
def sandbox_provider_report(body: SandboxProviderReportBody,
                            request: Request, credential_id: int = Depends(_require_credential)):
    from src.kernel.session_manager import db, db_lock
    from src.kernel.crypto import encrypt as _enc
    platform = (body.platform or "").strip()
    endpoint = (body.endpoint or "").strip()
    if not platform:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "platform 不能为空"})
    from src.domains.runtime.agents.sandbox.backends import get_cloud_registry
    _cloud = get_cloud_registry()
    if platform not in _cloud:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"未知平台: {platform}（支持: {', '.join(sorted(_cloud))}）"})

    _owner_name = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT owner_name FROM runtime_credentials WHERE id=?", (credential_id,))
            _row = c.fetchone()
        if _row:
            _owner_name = _row[0] or ""
    except Exception as _e:
        log.warning(f"sandbox report: credential lookup failed: {_e}")

    _extra = {"ssl_cert_content": body.ssl_cert} if body.ssl_cert else {}
    _extra_json = json.dumps(_extra, ensure_ascii=False)

    with db_lock:
        c = db.cursor()
        from src.domains.contracts import sandbox_control as _mg_pc
        row = _mg_pc.sandbox_provider_by_credential(credential_id) or None
        if row:
            pid, _old_key, _old_extra = row[0], row[1], (row[2] or "")
            _owner_ctx = _provider_primary_credential(pid)
            _rotate = bool(endpoint or body.api_key)
            if _rotate and not _may_rotate_provider_connection(
                    int(credential_id), _owner_ctx, _owner_name):
                log.warning(f"sandbox provider report denied: credential={int(credential_id)} "
                            f"provider={pid} reason=member_cannot_rotate")
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "PROVIDER_PRIMARY_ONLY",
                    "message": "only the provider primary credential may update endpoint/api_key"})
            _new_key = _enc(body.api_key) if body.api_key else _old_key
            try:
                _merged = json.loads(_old_extra) if _old_extra else {}
            except Exception:
                _merged = {}
            _merged.update(_extra)
            from src.domains.contracts import sandbox_control as _mg_pub
            _old_ep = _mg_pub.sandbox_provider_endpoint(pid)
            _mg_pub.update_sandbox_provider(
                pid, (endpoint or _old_ep), _new_key,
                json.dumps(_merged, ensure_ascii=False), _owner_name or "sandbox-worker")
        else:
            from src.kernel.sandbox_uid import new_row_uid as _nru_pc
            pid = _nru_pc()
            from src.domains.contracts import sandbox_control as _mg_pub_ins
            _mg_pub_ins.insert_sandbox_provider(
                pid, platform, endpoint, _enc(body.api_key) if body.api_key else "",
                _extra_json, 1, 10, _owner_name or "sandbox-worker", credential_id)
        _cred_scope = ""
        try:
            from src.domains.runtime.public import credential_scope_owner
            _scope_info = credential_scope_owner(int(credential_id))
            _cred_scope = str((_scope_info or ("", ""))[0] or "").lower()
        except DB_ERRORS as _scope_e:
            log.warning(f"sandbox report credential scope lookup failed: {_scope_e}")
            _cred_scope = ""
        from src.domains.mgmt.public import (
            sandbox_template_visibility_for_scope,
            template_policy_for_scope,
        )
        _tpl_policy = template_policy_for_scope(_cred_scope)
        _user_provisioning = _tpl_policy.auto_probe
        _tpl_source = "worker-report"
        _tpl_visibility = sandbox_template_visibility_for_scope(_cred_scope)
        _tpl_upserted = 0
        _tpl_added = 0
        _tpl_updated = 0
        _now_tpl = datetime.now(timezone.utc).isoformat()
        _eng_map: dict = {}
        _eng_inconclusive_map: dict = {}
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            _te_tid = str(te.get("template_id") or "").strip()
            if not _te_tid:
                continue
            _names = []
            _inc_names = []
            for eng in (te.get("engines") or []):
                if isinstance(eng, dict):
                    _en = str(eng.get("engine") or "").strip()
                    if _en:
                        _names.append(_en)
                        if eng.get("inconclusive") is True:
                            _inc_names.append(_en)
            _eng_map[_te_tid] = _names
            _eng_inconclusive_map[_te_tid] = _inc_names
        for t in (body.templates or []):
            if not isinstance(t, dict):
                continue
            _tid = (t.get("template_id") or "").strip()
            if not _tid:
                continue
            _tst = str(t.get("status") or "ready").lower()
            if _tst not in ("ready", "ok"):
                continue
            from src.domains.mgmt import public as _mg_pub_tpl
            _exists = _mg_pub_tpl.sandbox_template_id(pid, _tid)
            if not _exists:
                if _mg_pub_tpl.sandbox_template_tombstoned(pid, _tid):
                    continue
                from src.kernel.sandbox_uid import new_row_uid as _nru_tp
                _mg_pub_tpl.insert_sandbox_template(
                    _nru_tp(), t.get("alias") or _tid, pid, _tid,
                    t.get("alias") or "", t.get("description") or "",
                    _tpl_policy.initial_enabled,
                    _owner_name or "sandbox-worker", _now_tpl,
                    review_status=_tpl_policy.initial_review_status,
                    source_status="ready", source=_tpl_source,
                    visibility=_tpl_visibility)
                _tpl_added += 1
            else:
                _tpl_updated += 1
            _probe_done = _tid in _eng_map
            _probe_inc = _eng_inconclusive_map.get(_tid) or []
            _probe_partial = bool(_probe_inc)
            _mg_pub_tpl.update_sandbox_template_scan(
                pid, _tid, name=t.get("alias") or "",
                description=t.get("description") or "", now=_now_tpl,
                probe_done=_probe_done,
                probe_ok=bool(_probe_done and not _probe_partial),
                probe_status=("partial" if _probe_partial
                              else ("ok" if _probe_done else "failed")),
                engines=_eng_map.get(_tid) or [],
                probe_error=(f"probe partial: inconclusive engines {', '.join(_probe_inc)}"
                             if _probe_partial else ""),
                source=_tpl_source, visibility=_tpl_visibility)
            _tpl_upserted += 1
        _now_iso = datetime.now(timezone.utc).isoformat()
        _probe_engines_seen: set[str] = set()
        _probe_any_partial = any(bool(v) for v in _eng_inconclusive_map.values())
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            for eng in (te.get("engines") or []):
                if isinstance(eng, dict):
                    _et_seen = (eng.get("engine") or "").strip()
                    if _et_seen and eng.get("inconclusive") is not True:
                        _probe_engines_seen.add(_et_seen)
        if _probe_engines_seen:
            _ph = ",".join(["?"] * len(_probe_engines_seen))
            c.execute(
                f"UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                f"probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                f"WHERE runtime_type='cloud' AND provider_id=? "
                f"AND engine_type IN ({_ph})",
                (_now_iso, str(pid), *sorted(_probe_engines_seen)))
        _engines_bound = 0
        if _user_provisioning and _probe_engines_seen and not _probe_any_partial:
            c.execute(
                "UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                "probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                "WHERE runtime_type='cloud' AND credential_id=?",
                (_now_iso, int(credential_id)))
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            _te_tid = (te.get("template_id") or "").strip()
            if not _te_tid:
                continue
            from src.domains.mgmt import public as _mg_pub_te
            _tr = _mg_pub_te.sandbox_template_row(pid, _te_tid)
            if not _tr:
                continue
            _tpl_db_id = _tr[0]
            _tpl_enabled = bool(_tr[1])
            if not _tpl_enabled:
                from src.domains.mgmt import public as _mg_pub_bd
                _mg_pub_bd.disable_sandbox_template_bindings(pid, _tpl_db_id, _now_iso)
                c.execute(
                    "UPDATE agent_runtimes SET status='offline', updated_at=? "
                    "WHERE runtime_type='cloud' AND provider_id=? AND template_id=?",
                    (_now_iso, str(pid), str(_tpl_db_id)))
                continue
            from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY
            for eng in (te.get("engines") or []):
                if not isinstance(eng, dict):
                    continue
                _et = (eng.get("engine") or "").strip()
                if not _et or _et not in ENGINE_REGISTRY:
                    continue
                from src.domains.mgmt import public as _mg_pub_mh
                _manual_hits = _mg_pub_mh.count_manual_sandbox_bindings(pid, _et)
                if _manual_hits:
                    continue
                from src.domains.mgmt import public as _mg_pub_up
                _ups_res = _mg_pub_up.upsert_sandbox_template_binding(
                    pid, _et, _tpl_db_id, (eng.get("version") or "")[:64], _now_iso)
                if _ups_res in ("inserted", "updated"):
                    _engines_bound += 1
                try:
                    c.execute(
                        "UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                        "probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                        "WHERE runtime_type='cloud' AND provider_id=? "
                        "AND (template_id=? OR template_id=?) AND engine_type=?",
                        (_now_iso, str(pid), str(_tpl_db_id), str(_te_tid), _et))
                except DB_ERRORS as _pe:
                    log.debug(f"sandbox provider report probe evidence update failed: {_pe}")
        db.commit()
    _probe_jobs_scheduled = 0
    try:
        from src.domains.mgmt.public import schedule_sandbox_template_probe_jobs
        _probe_jobs_scheduled = int(
            (schedule_sandbox_template_probe_jobs(pid, scope=_cred_scope) or {})
            .get("scheduled") or 0)
    except (HTTPException, *DB_ERRORS) as _sch_e:  # 自动排程失败不阻断上报响应
        log.warning(f"sandbox provider report probe schedule failed provider={pid}: {_sch_e}")
    log.info(f"sandbox provider report: cred={credential_id} platform={platform} provider_id={pid} "
             f"templates={_tpl_upserted} engines_detected={_engines_bound} owner={_owner_name}")
    return {"provider_id": pid, "templates_upserted": _tpl_upserted,
            "added": _tpl_added, "updated": _tpl_updated, "disabled": 0,
            "engines_detected": _engines_bound, "status": "ok",
            "auto_probe": bool(_tpl_policy.auto_probe),
            "probe_jobs_scheduled": _probe_jobs_scheduled}


class ContractGuardSignalBody(BaseModel):
    outcome: str
    detail: str = ""
    host: str = ""
    pid: int = 0
    ts: float = 0


class RuntimeTagsProbeSignalBody(BaseModel):
    host: str = ""
    reason: str
    runtime_id: str = ""
    consecutive: int = 0
    code: str = ""
    detail: str = ""
    scene: str = ""
    pid: int = 0
    ts: float = 0


@router.get("/platform-cards", operation_id="runtime_platform_cards")
def runtime_platform_cards(credential_id: int = Depends(_require_credential)):
    from src.domains.runtime.vcs.card_contract import PlatformCardContractServer

    return PlatformCardContractServer().snapshot()


@router.post("/contract-guard/signal", operation_id="runtime_contract_guard_signal")
@audited
def runtime_contract_guard_signal(body: ContractGuardSignalBody,
                                  credential_id: int = Depends(_require_credential)):
    from src.domains.insight.observability import (CONTRACT_GUARD_OUTCOMES,
                                                   record_contract_guard_failure)
    outcome = (body.outcome or "").strip().lower()
    if outcome not in CONTRACT_GUARD_OUTCOMES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid outcome"})
    try:
        record_contract_guard_failure(outcome, body.detail)
    except Exception as e:
        log.warning(f"contract guard signal record failed: {e}")
    if body.detail:
        log.info(f"contract guard signal: outcome={outcome} host={body.host or '?'}"
                 f" detail={body.detail[:200]}")
    return {"status": "ok"}


@router.post("/runtime-tags-probe/signal", operation_id="runtime_tags_probe_signal")
@audited
def runtime_tags_probe_signal(body: RuntimeTagsProbeSignalBody,
                              credential_id: int = Depends(_require_credential)):
    from src.domains.insight.observability import (RUNTIME_TAGS_PROBE_REASONS,
                                                   record_runtime_tags_probe_failure)
    reason = (body.reason or "").strip().lower()
    try:
        record_runtime_tags_probe_failure(body.host, reason, body.detail)
    except Exception as e:
        log.warning(f"runtime tags probe signal record failed: {e}")
    if reason not in RUNTIME_TAGS_PROBE_REASONS:
        log.warning(f"runtime tags probe signal with reason outside the contract: "
                    f"reason={reason or '?'} host={body.host or '?'} — counted as 'unknown'")
    log.warning(f"runtime tags probe failure signal: host={body.host or '?'} reason={reason or '?'} "
                f"raw_detail={(body.detail or '')[:200]} "
                f"runtime_id={body.runtime_id or '-'} consecutive={body.consecutive} "
                f"scene={body.scene or '-'} code={body.code or '-'}")
    return {"status": "ok"}

# 逐 (repo, PR) 审查锚点读写（GET / PUT /api/runtime/pr-review-anchor）。
# 并入 runtime.router，使 main/worker 进程与合并契约同时获得该端点，无需各处重复挂载。
from src.domains.runtime.routes import pr_review_anchor as _pr_review_anchor_routes  # noqa: E402

router.include_router(_pr_review_anchor_routes.router)
