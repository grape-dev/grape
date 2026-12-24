"""Admin 全局 Worker：跨子模块共享的常量与 helper（A8 拆分）。

本模块不注册任何路由，只提供：
- 常量：治理枚举、scan 超时口径；
- 纯 helper：admin 身份投影、安装命令、治理校验、SQL 方言、global 归属判定；
- 跨域共享的守卫与选型：``_require_global_provider``、``_probe_executor_*``、
  ``_require_worker_executor``（worker-only 409 闸，§10.23）。

兼容说明：外部（tests / src/api/server_tasks.py 等）习惯通过 facade 模块
``src.domains.mgmt.admin.global_workers_routes`` 引用甚至 monkeypatch 这些符号。
因此 handler 内部对“可能被 patch 的 helper”统一写成 ``_support.facade().X(...)``，
在调用时到 facade 模块上解析，避免 ``from ... import X`` 在导入期固化旧对象。
"""
from __future__ import annotations

import importlib
import json
import re

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.env_values import env_int

_FACADE_MODULE = "src.domains.mgmt.admin.global_workers_routes"


def facade():
    """返回兼容 facade 模块（global_workers_routes）的当前模块对象。

    拆分后 handler 分散在子模块，外部测试仍按老路径 monkeypatch facade 上的
    符号（如 ``gw._require_global_provider``）。调用点必须经由 facade 在调用时
    解析，补丁才会生效；直接 ``from ... import 名字`` 会在导入期固化旧函数对象。
    """
    return importlib.import_module(_FACADE_MODULE)


_GOVERNANCE = {"legacy", "review"}

# ── 超时口径（B2）：默认值 + env 覆盖 ────────────────────────────────────────
# 常量名与默认取值是对外 import 面的一部分，保持不变。env 解析沿用
# ``src/kernel/env_values.env_int`` 口径：未设置/空白/非法 → 回落默认；低于下限 →
# 夹紧；不抛异常。常量在进程启动时解析一次；``*_timeout_sec()`` 是调用时解析版，
# 供需要「改 env 即生效」的调用点使用。逐值「来源（五源）/实测状态」注在常量旁，
# 汇总表见设计文档 §10.22.13「数值来源与调优」。

# 值 = 120；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>；实测状态：未测
#   （待测：按平台/模板数量分档各采 ≥50 次首扫端到端，取 p95 回填 §10.22.13）。
# env WORKER_SCAN_TIMEOUT_SEC：空白/非法回落 120；<5 夹紧。
_WORKER_SCAN_TIMEOUT_SEC_DEFAULT = 120
# 值 = 120；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>；实测状态：未测
#   （待测：kill 端到端 ≥50 次 p95；与 scan 共用同一窗口，避免两个入口阻塞上限分叉）。
# env WORKER_KILL_TIMEOUT_SEC：空白/非法回落 120；<5 夹紧。
_WORKER_KILL_TIMEOUT_SEC_DEFAULT = 120


def worker_scan_timeout_sec() -> int:
    """scan 回执等待上限（秒）：env ``WORKER_SCAN_TIMEOUT_SEC``，非法回落，下限 5。"""
    return env_int("WORKER_SCAN_TIMEOUT_SEC",
                   _WORKER_SCAN_TIMEOUT_SEC_DEFAULT, minimum=5)


def worker_kill_timeout_sec() -> int:
    """kill 回执等待上限（秒）：env ``WORKER_KILL_TIMEOUT_SEC``，非法回落，下限 5。"""
    return env_int("WORKER_KILL_TIMEOUT_SEC",
                   _WORKER_KILL_TIMEOUT_SEC_DEFAULT, minimum=5)


WORKER_SCAN_TIMEOUT_SEC = worker_scan_timeout_sec()
WORKER_KILL_TIMEOUT_SEC = worker_kill_timeout_sec()

# scan job 租约回收：running 超过该窗口未上报 → 回队列 / dead-letter。
# 值 = 600；来源：c) 沿用既有口径——worker claim 租约窗口 600s
#   （src/kernel/worker_job_contract.py：租约 = 5 × 120s 心跳）；实测状态：未测
#   （待测：最大 Provider 整轮扫描 p99 ×1.5，≥30 次，回填 §10.22.13）。
# env SCAN_JOB_TIMEOUT_SEC：空白/非法回落 600；低于回收下限 → 夹紧到下限。
_SCAN_JOB_TIMEOUT_SEC_DEFAULT = 600
# 值 = 60；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（防「仍在跑的慢 job 被
#   误杀」的硬地板，不是业务阈值）；实测状态：未测（待测：首扫 p95 反向校验）。
# env SCAN_JOB_TIMEOUT_FLOOR：空白/非法回落 60；<5 夹紧。
_SCAN_JOB_TIMEOUT_SEC_FLOOR_DEFAULT = 60


def scan_job_timeout_floor() -> int:
    """回收下限（秒）：env ``SCAN_JOB_TIMEOUT_FLOOR``，非法回落，下限 5。"""
    return env_int("SCAN_JOB_TIMEOUT_FLOOR",
                   _SCAN_JOB_TIMEOUT_SEC_FLOOR_DEFAULT, minimum=5)


def scan_job_timeout_sec() -> int:
    """scan job 租约窗口（秒）：env ``SCAN_JOB_TIMEOUT_SEC``，并夹紧到回收下限。"""
    return max(scan_job_timeout_floor(),
               env_int("SCAN_JOB_TIMEOUT_SEC", _SCAN_JOB_TIMEOUT_SEC_DEFAULT,
                       minimum=1))


SCAN_JOB_TIMEOUT_SEC_FLOOR = scan_job_timeout_floor()
SCAN_JOB_TIMEOUT_SEC_DEFAULT = scan_job_timeout_sec()

# 值 = 30 天；来源：a) 已有业务要求——设计文档 §10.22.7 数据保留（A7）
#   「默认保留 30 天」；实测状态：未测（待测：台账行增长速率/月与可回溯天数）。
# env PROBE_EVENT_RETENTION_DAYS：空白/非法回落 30；<1 夹紧（无「关掉清理」诉求）。
PROBE_EVENT_RETENTION_DAYS_DEFAULT = 30
# 值 = 30 天；来源：c) 沿用既有口径——§10.22.7 A7 同一保留期（scan job 台账）；
#   实测状态：未测（同上）。
# env SCAN_JOB_RETENTION_DAYS：空白/非法回落 30；<1 夹紧。
SCAN_JOB_RETENTION_DAYS_DEFAULT = 30

# 值 = 3600；来源：a) 已有业务要求——设计文档 §10.22.7「同一 1h 节流维护循环」；
#   实测状态：未测（待测：清理耗时与台账增速，定档后回填）。
# env WORKER_MAINTENANCE_PURGE_INTERVAL_SEC：空白/非法回落 3600；<60 夹紧。
MAINTENANCE_PURGE_INTERVAL_SEC = 3600


def probe_event_retention_days() -> int:
    """worker job 事件台账保留天数：env ``PROBE_EVENT_RETENTION_DAYS``，非法回落 30，<1 夹紧。"""
    return env_int("PROBE_EVENT_RETENTION_DAYS",
                   PROBE_EVENT_RETENTION_DAYS_DEFAULT, minimum=1)


def scan_job_retention_days() -> int:
    """scan job 台账保留天数：``SCAN_JOB_RETENTION_DAYS`` 优先，否则同一 A7 口径。"""
    fallback = probe_event_retention_days()
    return env_int("SCAN_JOB_RETENTION_DAYS", fallback, minimum=1)


def maintenance_purge_interval_sec() -> int:
    """维护循环节流（秒）：env ``WORKER_MAINTENANCE_PURGE_INTERVAL_SEC``，非法回落 3600，<60 夹紧。"""
    return env_int("WORKER_MAINTENANCE_PURGE_INTERVAL_SEC",
                   MAINTENANCE_PURGE_INTERVAL_SEC, minimum=60)


def _admin_user(admin: dict) -> dict:
    return {"id": admin.get("id"), "username": admin.get("username") or "",
            "token_type": "admin", "org_id": "", "org_role": "admin"}


def _command(token: str) -> str:
    from src.domains.mgmt.public import get_server_base_url
    base = (get_server_base_url() or "").rstrip("/")
    if not base:
        return ""
    return (f"curl -fsSL {base}/api/runtime/install | bash -s -- "
            f"--token {token} --server {base}")


def _validate_governance(value: str) -> str:
    v = (value or "").strip().lower()
    if v not in _GOVERNANCE:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "INVALID_GOVERNANCE",
            "message": "template_governance 必须为 legacy/review"})
    return v


def _insert_ignore_verb() -> str:
    from src.kernel.mysql_compat import get_db_backend
    return "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"


# C3：失败留痕不能把上游回显的 token / api_key 写进 append-only 审计链。
# 三个 admin 写操作（模板发布 / 沙箱杀箱 / job 重投）共用同一脱敏口径。
_AUDIT_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|secret|password|bearer)\b(\s*[=:]\s*|\s+)([^\s,;&'\"]+)")


def _redact_audit_error(error) -> str:
    """审计用错误文本：命中 token/api_key 形状一律打码，并截断到 300 字符。"""
    text = _AUDIT_SECRET_RE.sub(r"\1=***", str(error or ""))
    return text[:300]


# 三态归属判定：把「读不到」与「确属他人」分开，避免把 DB 抖动伪装成 404。
_PROVIDER_VISIBILITY_VISIBLE = "visible"
_PROVIDER_VISIBILITY_HIDDEN = "hidden"
_PROVIDER_VISIBILITY_UNKNOWN = "unknown"


def _provider_visibility_in_admin(primary_cred: int = 0, worker_ids=(),
                                  *, provider_id: str = "",
                                  log_failure: bool = True
                                  ) -> "tuple[str, BaseException | None]":
    """Provider 在 admin 管理面的三态归属：visible / hidden / unknown。

    语义不是「是否 global」：不同 scope（global/personal/repo）共用 Provider 模型，
    这里只回答管理面能否看到/操作它。
    - 无凭据（admin 直建、尚未接入 Worker）→ visible；
    - primary 凭据行缺失（吊销后的悬空引用）→ visible：列表把它放进「待修复」桶，
      写入口必须保留同一清理入口，否则悬空 Provider 永远删不掉；
    - 读取过程抛异常（跨域读不到/单库拓扑/DB 抖动）→ unknown，绝不降级成 hidden。
    第二个返回值只在 unknown 时有意义（原始异常，供调用方记录类型并留痕）。
    """
    ids = []
    if primary_cred:
        ids.append(int(primary_cred))
    ids.extend(int(x) for x in (worker_ids or []) if x)
    if not ids:
        return _PROVIDER_VISIBILITY_VISIBLE, None
    try:
        from src.domains.contracts.runtime_credentials_contract import credential_scope_owner
        from src.domains.mgmt.template_policy import policy_for_scope
        if primary_cred:
            _primary = credential_scope_owner(int(primary_cred))
            if _primary is None:
                return _PROVIDER_VISIBILITY_VISIBLE, None
            if policy_for_scope(_primary[0]).admin_visible:
                return _PROVIDER_VISIBILITY_VISIBLE, None
        for cid in ids[1 if primary_cred else 0:]:
            info = credential_scope_owner(cid)
            if info and policy_for_scope(info[0]).admin_visible:
                return _PROVIDER_VISIBILITY_VISIBLE, None
    except Exception as exc:  # noqa: BLE001 - 读失败不是越权事实：留给调用方 fail-open
        if log_failure:
            log.warning("admin provider visibility read failed provider=%s ids=%s error=%s: %s",
                        provider_id or "-", ids, type(exc).__name__,
                        _redact_audit_error(exc))
        return _PROVIDER_VISIBILITY_UNKNOWN, exc
    return _PROVIDER_VISIBILITY_HIDDEN, None


def _provider_visible_in_admin(primary_cred: int = 0, worker_ids=()) -> bool:
    """展示口径的布尔包装：unknown 按可见处理，与写入口判据一致。

    列表在批量读失败时回落到本函数逐条判定；读失败不再把 Provider 误标成
    「非全局」而从管理面消失（抖动/悬空时仍需清理入口）。
    """
    state, _err = _provider_visibility_in_admin(
        primary_cred, worker_ids, log_failure=False)
    return state != _PROVIDER_VISIBILITY_HIDDEN


def _audit_provider_visibility_read_failed(provider_id: str, admin: "dict | None",
                                           error: BaseException) -> None:
    """归属读失败留痕：action + provider_id + 异常类型（审计失败不阻断请求）。"""
    try:
        from src.domains.mgmt.auth.audit import log_audit

        log_audit("admin_provider_visibility_read_failed",
                  user_id=str((admin or {}).get("id") or ""),
                  operator_id=str((admin or {}).get("id") or ""),
                  detail={"action": "admin_provider_visibility_read_failed",
                          "provider_id": str(provider_id),
                          "error_type": type(error).__name__,
                          "error": _redact_audit_error(error)})
    except Exception as exc:  # noqa: BLE001 - 审计失败不阻断请求
        log.warning("admin provider visibility audit failed provider=%s: %s",
                    provider_id, exc)


def _require_global_provider(provider_id: str, *, admin: "dict | None" = None) -> None:
    """写入口（update/delete/kill）的归属闸：三态判定，不把读失败当 404。

    安全边界（fail-closed 部分）：读取**成功**且凭据确属 user/repo scope 时仍返回
    404（不暴露存在性）——admin 端点不得改/删他人的 Provider，这是横向越权边界，
    不能因为「管理员想清理」而放宽。

    fail-open 部分：只有归属读取本身失败（跨域读不到/单库拓扑缺表/DB 抖动）才放行。
    这时平台并没有拿到「不属于你」的事实，只拿到了「读不出来」；把它当 404 会让
    临时故障永久伪装成「Provider 不存在」，还可能挡住悬空 Provider 的合法清理。
    该降级会写 warning（provider_id + 异常类型）并在 audit 留痕，事后可回溯。
    """
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt") as c:
        c.execute("SELECT runtime_credential_id FROM grape_t_sandbox_provider_config WHERE id=?",
                  (provider_id,))
        row = c.fetchone()
        if not row:
            # provider 真不存在：存在性事实，404（与归属读失败区分开）。
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": "provider not found"})
        c.execute("SELECT credential_id FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                  (provider_id,))
        worker_ids = [x[0] for x in (c.fetchall() or [])]
    visibility, read_error = _provider_visibility_in_admin(
        int(row[0] or 0), worker_ids, provider_id=str(provider_id))
    if visibility == _PROVIDER_VISIBILITY_HIDDEN:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                          "message": "provider not found"})
    if visibility == _PROVIDER_VISIBILITY_UNKNOWN:
        # fail-open：请求继续；审计单独记录（helper 拿不到 actor）。
        _audit_provider_visibility_read_failed(
            provider_id, admin, read_error or RuntimeError("visibility read failed"))


def _template_engine_names(raw: str) -> list[str]:
    try:
        items = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return []
    out = []
    for item in items:
        name = item.get("engine") if isinstance(item, dict) else item
        name = (name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _probe_executor_fields(provider_id: str, mode: str = "worker") -> dict:
    """Probe 执行器展示字段（唯一执行面 = Worker pull，文档 §10.23）。

    历史 mgmt / auto 回落已删除：入队前一律走 executor 409 闸；读路径失败
    （unknown）放行，由 Worker claim 兜底（不伪造 409，也不伪造可用）。
    """
    from src.domains.mgmt.admin.executor_precheck import (
        executor_public_fields,
        probe_executor_gate,
    )
    fields = executor_public_fields(probe_executor_gate(provider_id))
    fields["executor_mode"] = "worker"
    return fields


def _probe_executor_mode(provider_id: str) -> str:
    """固定 worker。env ``PROBE_EXECUTOR`` 的 mgmt/auto 回落语义已删除。"""
    return "worker"


def _require_worker_executor(provider_id: str, *, error_code: str,
                             message: str = "") -> dict:
    """入队前的执行器闸（worker-only）：无在线 Worker → 409 ``error_code``。

    平台能力不匹配保留 ``NO_MATCHING_CAPABILITY``（语义更精确），其它 409
    统一改写成该入口自己的错误码（NO_SCAN_EXECUTOR / NO_TEMPLATE_CHECK_EXECUTOR）。
    """
    from fastapi import HTTPException

    from src.domains.mgmt.admin.executor_precheck import probe_executor_gate
    try:
        return probe_executor_gate(provider_id)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        _code = str(detail.get("error_code") or "")
        if _code == "NO_MATCHING_CAPABILITY":
            raise
        raise HTTPException(status_code=409, detail={
            "code": error_code,
            "error_code": error_code,
            # A14：无在线 Worker 的统一错误组；入口细分码保持 error_code 不变。
            "error_group": "WORKER_OFFLINE",
            "http_status": 409,
            "executor_count": int(detail.get("executor_count") or 0),
            "executor_state": str(detail.get("executor_state") or "none"),
            "executor_mode": "worker",
            "message": message or str(detail.get("message")
                                      or "no online Worker for this provider"),
        }) from exc


def queue_devbox_validation(provider_id: str, credential_id: int = 0,
                            created_by: str = "") -> dict:
    """DevBox Provider 新建后的统一收口：置 pending + 立即幂等入队 ``validate_cred``。

    复用唯一实现 :func:`src.domains.mgmt.public.requeue_provider_validation`
    （reset_pending + 配置指纹 + 旧指纹在途 job 作废 + 同指纹幂等去重），不另造
    入队协议。非 DevBox 平台不调用本函数（Cube 等平台不需要强制校验）。

    入队/状态写失败一律 ``log.error`` 并原样返回 ``queued=False`` + ``reason``：
    调用方必须把 ``validation`` / ``validation_status`` / ``job_id`` 放回响应体，
    不得静默（评审第 4 组：不 claim 的 Provider 不能长期靠首次 claim 自愈）。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        log.error("devbox validation skipped: provider_id missing")
        return {"provider_id": "", "status": "", "job_id": "", "queued": False,
                "reason": "provider_id_required", "deduplicated": False}
    try:
        from src.domains.mgmt.public import requeue_provider_validation
        info = requeue_provider_validation(
            pid, int(credential_id or 0), created_by=str(created_by or "")) or {}
    except Exception as exc:  # noqa: BLE001 - 失败必须在响应体体现，不能静默
        log.error(f"devbox validation enqueue crashed provider={pid} "
                  f"cred={credential_id}: {exc}")
        return {"provider_id": pid, "status": "", "job_id": "", "queued": False,
                "reason": "enqueue_exception", "deduplicated": False,
                "error": str(exc)[:300]}
    if not info.get("queued"):
        log.error(f"devbox validation not queued provider={pid} "
                  f"cred={credential_id} reason={info.get('reason') or 'unknown'}")
    info.setdefault("provider_id", pid)
    return info
