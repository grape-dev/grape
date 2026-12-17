from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.kernel.config import log
from src.kernel.issue_read_caller_metrics import normalize_operation
from src.kernel.repo_key import to_repo_key

VCS_STATUS_OK = "ok"
VCS_STATUS_MISSING = "vcs_missing"
#: 平台仓储凭据读到的 403 + /repos 探测确认仓库不存在（归档/删除/改名/解绑）：
#: 与 404/410 的 ``vcs_missing`` 共用同一台账、退避档位与短路闸；成因由
#: ``vcs_probe_result`` 与 ``vcs_last_error_code`` 派生（见 ``unreachable_reason``）。
VCS_STATUS_UNREACHABLE = "vcs_unreachable"

#: 不可达仓的失败次数达该阈值即停用订阅轮询（<1 关闭停用）。
#: 由 ``vcs_fail_count`` 派生，台账没有独立的停用列。
UNREACHABLE_DISABLE_THRESHOLD = 5

#: 退避档位（秒）：5min → 15min → 60min 封顶。封顶 1h 即验收项「≤1 次/小时」。
PERMANENT_BACKOFF_SECONDS = (300, 900, 3600)

#: 只有「资源在给定 URL 上不存在」的 404/410 才可能构成**仓库级**事实。400/401/403/422
#: 是「这一次请求/这一方凭据」的问题（非法编号、token 过期、无权限、参数不合法），
#: 既不能证明仓库已删，也不能代表其它调用方——QA 复审 Required 1 的口径。
REPO_ABSENCE_STATUSES = frozenset({404, 410})

#: 台账写入的凭据主体：
#: - ``CREDENTIAL_REPO``：平台仓储读 token（巡检/订阅读路径），探测与读用同一凭据，
#:   「读不到 issue」与「看不到仓库」同源，结论对这条链路可信；
#: - ``CREDENTIAL_CALLER``：调用方自带凭据（用户态 API）。它对仓库的可见性与平台凭据
#:   无关（私有仓/机器人失可见性时上游 /repos 同样返 404），**不得写仓库级台账**。
CREDENTIAL_REPO = "repo"
CREDENTIAL_CALLER = "caller"

#: 探测上游仓库的单请求超时（探测失败按 unknown fail-open，不误熔断）。
#: 五源 = 项目实测：批量复核 8 并发下上游 /repos 正常响应 < 1s，5s 覆盖 3 倍抖动余量；
#: 与同文件 STATE_CACHE_TTL(30s)、NOTE_MIN_INTERVAL(30s) 一起构成「30s 一轮最多 1 次探测」
#: 的预算。网关侧超时若长于 5s，探测本身仍按 fail-open 处理，不会误熔断。
PROBE_TIMEOUT_SECONDS = 5

#: 进程内台账缓存 TTL：多副本一致性以 DB 为准，缓存只防「同一轮每个 issue 各查一次库」。
STATE_CACHE_TTL_SECONDS = 30.0

#: 同一仓库「永久失败记账」的最小间隔（秒）。批量复核是 8 并发 × N 条 issue，
#: 若每条 404 都读一次库再写一次台账，孤儿仓库卡会把 DB 打成热点。间隔内的重复
#: 失败只返回当前状态（不写），首次失败/到点探测不受影响。
#: 用注入的 now（逻辑时间）判定，测试可精确构造。
NOTE_MIN_INTERVAL_SECONDS = 30.0

#: 放行一次探测后的**租约**：占位期间同一仓库的其它并发读一律继续短路（0 上游）。
#: 8 并发批量复核在同一个 due 时点只允许 1 个线程走出熔断；租约短于最小退避档位
#: （300s），到期仍未落新状态时允许下一个线程再放行一次。
PROBE_LEASE_SECONDS = 60.0

_STATE_CACHE: dict[str, tuple[float, dict]] = {}
_LAST_NOTE_AT: dict[str, datetime] = {}
#: repo_key -> 探测租约到期时刻（time.monotonic）
_PROBE_LEASES: dict[str, float] = {}
#: 已输出过「停用」汇总告警的仓库：同一停用周期只告警一条，恢复/重置后重新武装。
_UNREACHABLE_ALERTED: set[str] = set()
_CACHE_LOCK = threading.Lock()

#: 调用方错误日志的窗口去重器（惰性单例）。窗口与上游日志同源：
#: ``GRAPE_UPSTREAM_LOG_WINDOW_SECONDS``（默认 60s，与巡检/回填周期同量级）。
_CALLER_LOG_DEDUPER = None
_CALLER_LOG_LOCK = threading.Lock()

#: 调用方永久失败的键级退避（Issue #6814）：同一 (repo_key, operation) 失败后 1h 内
#: 不再打上游。状态只留进程内存——403 是「这一方凭据」的现象，不能写仓库级台账
#: （#3759 铁律）。退避 ≥1 次/小时对应验收口径；恢复 200 时整键清除。
CALLER_BACKOFF_SECONDS = 3600.0

#: 平台仓储凭据下可进入仓级不可达台账的状态码（需探测确认仓库不存在）。
#: 只认 403：401 是凭据失效、422 是参数不合法，都与「仓库是否还在」无关。
REPO_UNREACHABLE_STATUSES = frozenset({403})

#: 只有凭据/权限域的永久失败才升级为键级退避（Issue #6814 QA 复审）：
#: - 401/403：这一方凭据看不到仓库/无权操作，换 provider、补协作者或换 token 才恢复，
#:   对整条 ``(repo_key, operation)`` 链路同源；
#: - 422：上游拒绝这组凭据/参数组合，同源不可自愈。
#: 404/410 是**资源级**事实（某条 issue 不存在），与仓库和调用方凭据无关；若并入同一
#: 归一键，一条不存在的 issue 就会把该仓其它 issue 读短路成 404/unknown，覆盖既有
#: 每 issue 语义（HTTP 路由与平台读路径都要保持原状）。它们只计指标、打日志，不退避。
CALLER_BACKOFF_STATUSES = frozenset({401, 403, 422})

#: key -> 到期时刻（UTC datetime）。key = f"{repo_key}:{normalize_operation(operation)}"，
#: operation 的数字段（issue 号）归一为 ``_``——仅凭据域状态复用该键，404/410 不入键。
_CALLER_BACKOFF: dict[str, datetime] = {}
#: key -> 退避期内上次的凭据域失败状态码；HTTP 路由据此在退避期原样回放 401/403/422。
_CALLER_LAST_STATUS: dict[str, int] = {}
#: 已输出过归属人提示的键：同一键只在首次告警时给一次处置指引，退避到期重试不重复。
_CALLER_HINTED: set[str] = set()


def _caller_log_deduper():
    global _CALLER_LOG_DEDUPER
    if _CALLER_LOG_DEDUPER is None:
        with _CALLER_LOG_LOCK:
            if _CALLER_LOG_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                try:
                    _win = max(1.0, float(os.environ.get(
                        "GRAPE_UPSTREAM_LOG_WINDOW_SECONDS", "") or 60.0))
                except (TypeError, ValueError):
                    _win = 60.0
                _CALLER_LOG_DEDUPER = WindowDeduper(_win)
    return _CALLER_LOG_DEDUPER


def clear_cache() -> None:
    global _CALLER_LOG_DEDUPER
    with _CACHE_LOCK:
        _STATE_CACHE.clear()
        _LAST_NOTE_AT.clear()
        _PROBE_LEASES.clear()
        _CALLER_BACKOFF.clear()
        _CALLER_LAST_STATUS.clear()
        _CALLER_HINTED.clear()
        _UNREACHABLE_ALERTED.clear()
    with _CALLER_LOG_LOCK:
        _CALLER_LOG_DEDUPER = None


def unreachable_disable_threshold() -> int:
    """停用阈值（env ``GRAPE_REPO_UNREACHABLE_DISABLE_THRESHOLD``，<1 = 不停用）。"""
    raw = (os.environ.get("GRAPE_REPO_UNREACHABLE_DISABLE_THRESHOLD") or "").strip()
    if not raw:
        return UNREACHABLE_DISABLE_THRESHOLD
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return UNREACHABLE_DISABLE_THRESHOLD


def repo_unreachable(repo_key: str, *, fresh: bool = False) -> bool:
    """仓级台账是否已判定该仓库不可达（``vcs_unreachable`` / ``vcs_missing``）。

    只读平台仓储凭据写入的台账：调用方凭据看不到仓库不构成这里的事实，
    因此读侧（reason 派生、任务收敛）只认这一份状态。
    """
    return _short_circuited(state(repo_key, fresh=fresh))


def unreachable_reason(st: dict) -> str:
    """台账上的不可达成因，从 ``vcs_probe_result`` 与 ``vcs_last_error_code`` 派生。

    探测确认仓库不存在 → ``repo_not_found``；探测结论缺失时按上游状态码归因。
    台账没有独立的原因列（``managed_repos`` 的可写 VCS 列固定）。
    """
    status = (st or {}).get("vcs_status")
    if status not in (VCS_STATUS_MISSING, VCS_STATUS_UNREACHABLE):
        return ""
    if str((st or {}).get("vcs_probe_result") or "") == "missing":
        return "repo_not_found"
    code = str((st or {}).get("vcs_last_error_code") or "").strip()
    return f"upstream_{code}" if code else "repo_unreachable"


def is_permanent_status(status: Any) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code != 429


def is_repo_absence_status(status: Any) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code in REPO_ABSENCE_STATUSES


def is_caller_backoff_status(status: Any) -> bool:
    """凭据/权限域永久失败才建 caller 级键退避；404/410 等资源级状态不建。"""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code in CALLER_BACKOFF_STATUSES


def _is_unreachable_status(status: Any) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code in REPO_UNREACHABLE_STATUSES


def backoff_seconds(fail_count: int) -> int:
    try:
        n = int(fail_count)
    except (TypeError, ValueError):
        n = 1
    if n < 1:
        n = 1
    idx = min(n - 1, len(PERMANENT_BACKOFF_SECONDS) - 1)
    return PERMANENT_BACKOFF_SECONDS[idx]


def _now(now: Optional[datetime] = None) -> datetime:
    return now or datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(raw: Any) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)



def _mgmt_lib():
    try:
        from src.kernel.domain_read import mgmt_lib
        lib = mgmt_lib(foreign_only=False)
        if lib is not None:
            return lib
    except Exception:  # noqa: BLE001 - lib 只是加速通道，不可用即回落
        pass
    try:
        from src.domains import mgmt as _mgmt_pkg  # noqa: F401
        from src.domains.mgmt import public as _mgmt_public
        return _mgmt_public
    except Exception:  # noqa: BLE001
        return None


def _read_state_db(repo_key: str) -> Optional[dict]:
    lib = _mgmt_lib()
    if lib is None:
        return None
    try:
        row = lib.get_repo_vcs_health(repo_key)
        return dict(row or {})
    except Exception as exc:  # noqa: BLE001
        log.debug(f"issue_poll_breaker: read state failed {repo_key}: {exc}")
        return None


def _write_state_db(repo_key: str, fields: dict) -> bool:
    if not fields:
        return True
    lib = _mgmt_lib()
    if lib is None:
        return False

    def _apply() -> int:
        return int(lib.set_repo_vcs_health(repo_key, dict(fields)) or 0)

    try:
        from src.kernel import cross_write
        if cross_write.submit_if_lib(lib, "mgmt", "repo_vcs_health_update",
                                     f"repo-vcs-health:{repo_key}",
                                     {"repo_key": repo_key, "fields": dict(fields)},
                                     _apply, log=log):
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"issue_poll_breaker: cross write failed, fallback to lib ({repo_key}): {exc}")
    try:
        _apply()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"issue_poll_breaker: persist state failed {repo_key}: {exc}")
        return False


def state(repo_key: str, *, fresh: bool = False) -> dict:
    rk = to_repo_key(repo_key)
    if not rk:
        return {}
    _now_mono = time.monotonic()
    if not fresh:
        with _CACHE_LOCK:
            entry = _STATE_CACHE.get(rk)
        if entry and _now_mono - entry[0] < STATE_CACHE_TTL_SECONDS:
            return dict(entry[1])
    row = _read_state_db(rk)
    if row is None:
        return {}
    with _CACHE_LOCK:
        _STATE_CACHE[rk] = (_now_mono, dict(row))
    return dict(row)


def _update_state(repo_key: str, fields: dict) -> dict:
    rk = to_repo_key(repo_key)
    cur = state(rk, fresh=True)
    merged = dict(cur)
    merged.update({k: v for k, v in fields.items()})
    ok = _write_state_db(rk, fields)
    with _CACHE_LOCK:
        _STATE_CACHE[rk] = (time.monotonic(), dict(merged))
    if not ok:
        log.debug(f"issue_poll_breaker: state not persisted, process-local only ({rk})")
    return merged



def probe_repo(repo_key: str, *, client=None) -> str:
    rk = to_repo_key(repo_key)
    if not rk:
        return "unknown"
    try:
        if client is None:
            from src.domains.runtime.pipeline.event_pipeline import (
                _build_issue_read_client, _resolve_issue_read_token)
            token = _resolve_issue_read_token(rk)
            if not token:
                return "unknown"
            client = _build_issue_read_client(rk, token)
        info = client.get_repo_info(timeout=PROBE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"issue_poll_breaker: probe failed {rk}: {exc}")
        return "unknown"
    if not isinstance(info, dict):
        return "unknown"
    err = str(info.get("error") or "").strip()
    status = info.get("status_code")
    if str(status) == "404":
        return "missing"
    if err:
        # 401/403 可能是 token 局部失效或权限错配——探测不确定就不熔断（fail-open）。
        return "unknown"
    return "exists"


def _probe_due(st: dict, now: datetime) -> bool:
    if _short_circuited(st):
        due_at = _parse_iso(st.get("vcs_next_probe_at"))
        return due_at is None or now >= due_at
    last_probe = _parse_iso(st.get("vcs_probe_at"))
    if last_probe is None:
        return True
    return (now - last_probe).total_seconds() >= backoff_seconds(st.get("vcs_fail_count") or 1)



def _short_circuited(st: dict) -> bool:
    """该仓是否处于「不可读上游」的仓级负缓存状态（缺失 / 不可达）。"""
    return bool(st) and st.get("vcs_status") in (
        VCS_STATUS_MISSING, VCS_STATUS_UNREACHABLE)


def _disabled(st: dict) -> bool:
    """停用态：不可达仓的失败次数达阈值后订阅轮询完全停机，直到 ``reset``。

    由 ``vcs_fail_count`` 派生（台账没有停用列）：清零计数即解除停用，
    因此 ``note_recovery`` / ``reset`` 不需要写额外字段。
    """
    if not st or st.get("vcs_status") != VCS_STATUS_UNREACHABLE:
        return False
    threshold = unreachable_disable_threshold()
    if threshold < 1:
        return False
    return int(st.get("vcs_fail_count") or 0) >= threshold


def blocked(repo_key: str, *, now: Optional[datetime] = None) -> tuple[bool, dict]:
    st = state(repo_key)
    if not _short_circuited(st):
        return False, st
    if _disabled(st):
        return True, st
    due_at = _parse_iso(st.get("vcs_next_probe_at"))
    if due_at is None:
        return False, st
    if _now(now) >= due_at:
        return False, st
    return True, st


def allow_read(repo_key: str, *, now: Optional[datetime] = None) -> tuple[bool, dict]:
    st = state(repo_key)
    if not _short_circuited(st):
        return True, st
    if _disabled(st):
        # 停用后不再放行探测：上游读归零。恢复只在 ``reset``——停用期间没有读，
        # 也就没有「读到 200」或「探测 exists」的回写路径。
        return False, st
    due_at = _parse_iso(st.get("vcs_next_probe_at"))
    if due_at is None:
        return True, st
    _now_dt = _now(now)
    if _now_dt < due_at:
        return False, st
    rk = to_repo_key(repo_key)
    lease_until = _now_dt + timedelta(seconds=PROBE_LEASE_SECONDS)
    with _CACHE_LOCK:
        # 单次持锁完成「判断 + 置位」：并发线程里只有一个能看到未占位状态。
        existing = _PROBE_LEASES.get(rk)
        if existing is not None and time.monotonic() < existing:
            return False, st
        _PROBE_LEASES[rk] = time.monotonic() + PROBE_LEASE_SECONDS
    # 占位同时前移台账时间：其它进程/其它副本从 DB 也看到「已放行一次」。
    try:
        _update_state(rk, {"vcs_next_probe_at": _iso(lease_until)})
    except Exception as exc:  # noqa: BLE001 - 占位写失败只退回进程内单飞
        log.debug(f"issue_poll_breaker: probe lease not persisted {rk}: {exc}")
    log.info(f"issue_poll_breaker: repo {rk} released for one probe attempt "
             f"(previous next_probe_at={_iso(due_at)})")
    st = dict(st)
    st.update({"vcs_next_probe_at": _iso(lease_until)})
    return True, st


def _throttle_note(rk: str, now_dt: datetime) -> bool:
    with _CACHE_LOCK:
        _last = _LAST_NOTE_AT.get(rk)
        if _last is not None and (now_dt - _last).total_seconds() < NOTE_MIN_INTERVAL_SECONDS:
            return True
        _LAST_NOTE_AT[rk] = now_dt
        return False


def _caller_key(repo_key: str, operation: str) -> str:
    return f"{repo_key}:{normalize_operation(operation)}"


def _caller_failure_hint(status_code: Any) -> str:
    """首次告警的归属人提示：按状态码分型「资源不存在 / 凭据或权限 / 请求不合法」。"""
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        code = 0
    if code == 404:
        return ("hint=caller-scoped resource not found for this credential "
                "(not repo absence): verify the owner/repo and issue number")
    if code in (401, 403):
        return ("hint=caller credential issue, not repo absence: "
                "if the credential type is not a session-level token, switch to a session "
                "token (tk_/tko_) — otherwise rebind the provider or add the bot/user as a "
                "collaborator so the upstream repo becomes visible")
    return ("hint=caller-scoped permanent request failure, not repo absence: check the "
            "request parameters and the caller credential")


def allow_caller_read(repo_key: str, *, operation: str = "",
                      now: Optional[datetime] = None) -> bool:
    """调用方读是否放行（Issue #6814）。退避期内返回 False（0 上游请求）。

    到点后清键放行一次；读到 200 时由 ``note_caller_recovery`` 提前清除。
    """
    rk = to_repo_key(repo_key)
    if not rk:
        return True
    key = _caller_key(rk, operation)
    now_dt = _now(now)
    with _CACHE_LOCK:
        deadline = _CALLER_BACKOFF.get(key)
        if deadline is None:
            return True
        if now_dt < deadline:
            return False
        _CALLER_BACKOFF.pop(key, None)
        _CALLER_LAST_STATUS.pop(key, None)
        # 到期只放行一次探测：保留 _CALLER_HINTED，使「首次告警仅一次」在重试仍失败时成立。
        return True


def caller_backoff_status(repo_key: str, *, operation: str = "",
                          now: Optional[datetime] = None) -> Optional[int]:
    """退避期内返回上次的永久失败状态码；不在退避期（或已到期放行）返回 None。

    HTTP 读路由在调用上游前用它短路：按原状态码回放 401/403/422（不改对外契约），
    退避期内 0 上游请求。到期边界与 ``allow_caller_read`` 一致。
    """
    rk = to_repo_key(repo_key)
    if not rk:
        return None
    key = _caller_key(rk, operation)
    with _CACHE_LOCK:
        deadline = _CALLER_BACKOFF.get(key)
        if deadline is None or _now(now) >= deadline:
            return None
        return _CALLER_LAST_STATUS.get(key)


def note_caller_recovery(repo_key: str, *, operation: str = "") -> bool:
    """读到 200 时清除该 (repo_key, operation) 的调用方退避与提示状态。"""
    rk = to_repo_key(repo_key)
    if not rk:
        return False
    key = _caller_key(rk, operation)
    with _CACHE_LOCK:
        had = key in _CALLER_BACKOFF or key in _CALLER_HINTED
        _CALLER_BACKOFF.pop(key, None)
        _CALLER_LAST_STATUS.pop(key, None)
        _CALLER_HINTED.discard(key)
    return had


def note_caller_error(repo_key: str, status_code: Any, *,
                      operation: str = "", now: Optional[datetime] = None) -> dict:
    rk = to_repo_key(repo_key)
    if not rk or not is_permanent_status(status_code):
        return state(rk)
    # 每次失败都计入指标（维度 repo_key/status_code/operation，install 前 no-op），
    # 让个人仓/跨组织仓 403 可按仓聚合查询，而不是只存在于日志。
    try:
        from src.kernel import issue_read_caller_metrics as _caller_metrics
        _caller_metrics.observe(rk, status_code, operation)
    except Exception:  # noqa: BLE001 - 指标失败不得改变读路径语义
        pass
    key = _caller_key(rk, operation)
    _backs_off = is_caller_backoff_status(status_code)
    if _backs_off:
        with _CACHE_LOCK:
            _CALLER_BACKOFF[key] = _now(now) + timedelta(seconds=CALLER_BACKOFF_SECONDS)
            _CALLER_LAST_STATUS[key] = int(status_code)
            _first_hint = key not in _CALLER_HINTED
            if _first_hint:
                _CALLER_HINTED.add(key)
    else:
        # 资源级状态（404/410 等）不进退避键，也不占用「首告警仅一次」标记——
        # 否则一条不存在的 issue 会把后续真正的凭据告警降噪掉。
        _first_hint = True
    # QA 复审 Optional：调用方轮询不存在的 issue 时本函数逐请求打一条 info，会抵掉
    # 本 Issue 的降噪收益 → 复用 kernel 的窗口去重（同 key 窗口内首条 info，其余
    # 降 debug 并计入折叠数），窗口长度与上游日志同源（GRAPE_UPSTREAM_LOG_WINDOW_SECONDS）。
    _msg = (f"issue_poll_breaker: caller-scoped permanent failure {rk} "
            f"(status={status_code} on {operation or 'read'}); "
            f"repo ledger untouched (credential/request error, not repo absence)")
    if not _backs_off:
        _msg += "; resource-scoped 404/410 keeps per-issue semantics, no repo-wide backoff"
    _dec = _caller_log_deduper().note(f"{key}:{status_code}")
    if _dec.emit_full:
        _msg += (f" (deduped folded={_dec.folded})" if _dec.folded else "")
        if _first_hint:
            _msg += f"; {_caller_failure_hint(status_code)}"
        log.info(_msg)
    else:
        log.debug(_msg + f" (windowed folded={_dec.folded})")
    return state(rk)


def _unreachable_alert_once(rk: str, st: dict, fail_count: int,
                            archive_reason: str = "") -> None:
    """停用汇总告警：同一停用周期只发一条（``_UNREACHABLE_ALERTED`` 按仓去重）。"""
    with _CACHE_LOCK:
        if rk in _UNREACHABLE_ALERTED:
            return
        _UNREACHABLE_ALERTED.add(rk)
    log.error(
        f"issue_poll_breaker: repo {rk} subscription polling DISABLED after "
        f"{fail_count} unreachable failure(s) (vcs_status={st.get('vcs_status')}, "
        f"reason={unreachable_reason(st)}, "
        f"archive={archive_reason or 'n/a'}, "
        f"last_error={st.get('vcs_last_error_code') or '?'} at "
        f"{st.get('vcs_last_error_at') or '?'}); no upstream read for this repo "
        f"until a manual reset (issue_poll_breaker.reset)")


def _note_repo_unreachable(rk: str, status_code: Any, *, operation: str = "",
                           archive_reason: str = "",
                           now: Optional[datetime] = None) -> Optional[dict]:
    """平台仓储凭据读到的 403 → 探测确认仓库不存在时才写仓级台账。

    返回写入后的台账（已落不可达 / 已清账）；返回 ``None`` 表示**本次没有写仓级
    台账**（探测未到点 / 探测不确定 / 已停用 / 探测确认仓库存在已清账），调用方按
    原口径走调用方级键退避。403 本身只说明这一方凭据没有权限，不能单独构成
    「仓库不可达」的事实。

    ``archive_reason`` 是上游错误文本的归档特征（``repo_archive.classify``），只进
    告警文案；台账的不可达成因由 ``unreachable_reason`` 从台账列派生。
    """
    _now_dt = _now(now)
    st = state(rk, fresh=True)
    if _disabled(st):
        return st
    if _throttle_note(rk, _now_dt):
        return None
    if not _probe_due(st, _now_dt):
        return None
    result = probe_repo(rk)
    if result == "exists":
        if _short_circuited(st):
            # 仓库仍在上游：403 只是这一方凭据没权限 → 按 404 分支同口径清仓级
            # 不可达台账并重新武装停用告警，读侧恢复，退避只剩调用方级键退避。
            _update_state(rk, {
                "vcs_status": VCS_STATUS_OK,
                "vcs_missing_since": "",
                "vcs_last_error_code": "",
                "vcs_next_probe_at": "",
                "vcs_fail_count": 0,
                "vcs_probe_result": result,
                "vcs_probe_at": _iso(_now_dt),
            })
            with _CACHE_LOCK:
                _UNREACHABLE_ALERTED.discard(rk)
            log.info(f"issue_poll_breaker: repo {rk} probe=exists on {status_code}, "
                     f"negative cache cleared; subscription reads resumed")
        return None
    if result != "missing":
        log.debug(f"issue_poll_breaker: repo {rk} probe={result} on "
                  f"{status_code}, repo ledger untouched (not repo absence)")
        return None
    fail_count = int(st.get("vcs_fail_count") or 0) + 1
    threshold = unreachable_disable_threshold()
    _disabling = threshold > 0 and fail_count >= threshold
    fields: dict[str, Any] = {
        "vcs_status": VCS_STATUS_UNREACHABLE,
        "vcs_last_error_code": str(status_code),
        "vcs_last_error_at": _iso(_now_dt),
        "vcs_fail_count": fail_count,
        "vcs_probe_result": result,
        "vcs_probe_at": _iso(_now_dt),
        # 停用态不再排探测时点：读侧永久短路，``_disabled`` 的 fail_count 判据
        # 与这条空串一起构成「本轮不再放行」。
        "vcs_next_probe_at": "" if _disabling else _iso(
            _now_dt + timedelta(seconds=backoff_seconds(fail_count))),
    }
    merged = _update_state(rk, fields)
    if _disabling:
        _unreachable_alert_once(rk, merged, fail_count, archive_reason)
    else:
        log.warning(
            f"issue_poll_breaker: repo {rk} marked {VCS_STATUS_UNREACHABLE} "
            f"(upstream {status_code} on {operation or 'issue read'}, probe=missing, "
            f"fail_count={fail_count}, next_probe={fields['vcs_next_probe_at']}); "
            f"subscription reads back off until then")
    return merged


def note_permanent_failure(repo_key: str, status_code: Any, *,
                           operation: str = "", now: Optional[datetime] = None,
                           credential: str = CREDENTIAL_REPO,
                           archive_reason: str = "") -> dict:
    rk = to_repo_key(repo_key)
    if not rk or not is_permanent_status(status_code):
        return state(rk)
    if credential != CREDENTIAL_REPO or not is_repo_absence_status(status_code):
        # 403 分支（Issue #7405）：平台仓储凭据读到 403 且 /repos 探测确认仓库不存在
        # → 写仓级不可达台账（与 404 共用退避档位与停用闸）；探测不确定则退回调用方
        # 级键退避，绝不把「这一方凭据无权限」当成仓库不存在。
        if credential == CREDENTIAL_REPO and _is_unreachable_status(status_code):
            _st = _note_repo_unreachable(rk, status_code, operation=operation,
                                        archive_reason=archive_reason, now=now)
            if _st is not None:
                return _st
        return note_caller_error(rk, status_code, operation=operation, now=now)
    _now_dt = _now(now)
    if _throttle_note(rk, _now_dt):
        # 同仓库短时间内的重复失败：不重复读库/写台账（告警量也不放大）。
        return state(rk)
    st = state(rk, fresh=True)
    fail_count = int(st.get("vcs_fail_count") or 0) + 1
    fields: dict[str, Any] = {
        "vcs_last_error_code": str(status_code),
        "vcs_last_error_at": _iso(_now_dt),
        "vcs_fail_count": fail_count,
    }
    if _probe_due(st, _now_dt):
        result = probe_repo(rk)
        fields["vcs_probe_result"] = result
        fields["vcs_probe_at"] = _iso(_now_dt)
        if result == "missing":
            fields["vcs_status"] = VCS_STATUS_MISSING
            fields["vcs_missing_since"] = st.get("vcs_missing_since") or _iso(_now_dt)
            fields["vcs_next_probe_at"] = _iso(
                _now_dt + timedelta(seconds=backoff_seconds(fail_count)))
            log.warning(
                f"issue_poll_breaker: repo {rk} marked {VCS_STATUS_MISSING} "
                f"(upstream {status_code} on {operation or 'issue read'}, "
                f"probe=missing, fail_count={fail_count}, "
                f"next_probe={fields['vcs_next_probe_at']}); per-issue VCS reads "
                f"are short-circuited until then")
        elif result == "exists":
            # 仓库确实存在 → 只是这条 issue 不在上游：不熔断仓库，并清除既有熔断。
            fields["vcs_status"] = VCS_STATUS_OK
            fields["vcs_missing_since"] = ""
            fields["vcs_next_probe_at"] = ""
        else:
            # 探测不确定（无 token/超时/401/403）：**不得**据此解除已确认的熔断
            # （QA 复审 Required 2-②：一次 5s 超时就把已确认的 vcs_missing 洗白）。
            # 未熔断时保持 ok；已熔断时保持原短路状态并把探测时间再推迟一档。
            if _short_circuited(st):
                fields["vcs_status"] = st.get("vcs_status")
                fields["vcs_missing_since"] = st.get("vcs_missing_since") or _iso(_now_dt)
                fields["vcs_next_probe_at"] = _iso(
                    _now_dt + timedelta(seconds=backoff_seconds(fail_count)))
                log.info(f"issue_poll_breaker: repo {rk} probe=unknown during "
                         f"{fields['vcs_status']}, fuse kept, next_probe="
                         f"{fields['vcs_next_probe_at']}")
            else:
                fields["vcs_status"] = VCS_STATUS_OK
                fields["vcs_next_probe_at"] = ""
    return _update_state(rk, fields)


def _state_is_dirty(st: dict) -> bool:
    return bool(_short_circuited(st)
                or int(st.get("vcs_fail_count") or 0)
                or st.get("vcs_last_error_code")
                or st.get("vcs_next_probe_at"))


def note_recovery(repo_key: str, *, operation: str = "",
                  now: Optional[datetime] = None) -> bool:
    rk = to_repo_key(repo_key)
    if not rk:
        return False
    st = state(rk)
    if not st or not _state_is_dirty(st):
        return False
    st = state(rk, fresh=True)
    if not st or not _state_is_dirty(st):
        return False
    was_missing = _short_circuited(st)
    _update_state(rk, {
        "vcs_status": VCS_STATUS_OK,
        "vcs_missing_since": "",
        "vcs_last_error_code": "",
        "vcs_next_probe_at": "",
        "vcs_fail_count": 0,
    })
    with _CACHE_LOCK:
        _PROBE_LEASES.pop(rk, None)
        _UNREACHABLE_ALERTED.discard(rk)
    if was_missing:
        log.info(f"issue_poll_breaker: repo {rk} recovered (operation={operation or 'read'}), "
                 f"negative cache cleared; subscription reads resumed")
    return was_missing


def drop_cache(repo_key: str) -> None:
    rk = to_repo_key(repo_key)
    if not rk:
        return
    with _CACHE_LOCK:
        _STATE_CACHE.pop(rk, None)
        _LAST_NOTE_AT.pop(rk, None)
        _PROBE_LEASES.pop(rk, None)


def reset(repo_key: str, *, reason: str = "ops_reset",
          now: Optional[datetime] = None) -> dict:
    rk = to_repo_key(repo_key)
    if not rk:
        return {}
    with _CACHE_LOCK:
        _LAST_NOTE_AT.pop(rk, None)
        _PROBE_LEASES.pop(rk, None)
        _UNREACHABLE_ALERTED.discard(rk)
    _update_state(rk, {
        "vcs_status": VCS_STATUS_OK,
        "vcs_missing_since": "",
        "vcs_last_error_code": "",
        "vcs_last_error_at": "",
        "vcs_probe_result": "",
        "vcs_probe_at": "",
        "vcs_next_probe_at": "",
        "vcs_fail_count": 0,
    })
    log.info(f"issue_poll_breaker: repo {rk} breaker reset (reason={reason})")
    return state(rk, fresh=True)