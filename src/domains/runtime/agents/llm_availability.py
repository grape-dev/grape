"""任务级 LLM 可用性判断 + LLM 作用域推导（唯一口径）。

语义真源是 env 组装用的选择器
``agents/sandbox/llm_cred_selector.select_llm_cred_ex``；本模块按同一分支顺序做
「存在性」判断，不新造规则：

- 只判「有没有可用行」（``enabled=1`` 由 mgmt public 原语保证），**不解密** api_key；
  密文损坏属 env 组装的 ``ENV_ASSEMBLY_*`` 通道，不是「没配置」。
- 判定按「一轮 claim」缓存（调用方传 ``cache``），避免逐候选重复查库。
- 作用域推导（mode/repo_key）与 ``routes/runtime.py::_assemble_llm_credentials``
  同源：引擎 ``runtime_info.engine_type`` + Provider 关联凭据
  ``runtime_credentials.scope``（global→global / repo→repo / 其它→user），两侧共用。

表归属（A11）：三张 LLM 凭据表归 mgmt，本模块经 ``llm_cred_selector`` 读取，
不持有 SQL、不 import mgmt。判定过程失败一律 fail-open（不把探测失败写成「没配置」）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log

# 错误码（任务级 blocked 标记；worker 侧终态曾用 LLM_CRED_MISSING，两者语义不同：
# 本码表示「平台在 claim 前就没让任务开始」，LLM_CRED_MISSING 表示「env 组装期缺凭据」）。
LLM_NOT_CONFIGURED = "LLM_NOT_CONFIGURED"

# reason：缺的是哪一级凭据（机器可读，UI/日志/审计共用）。
REASON_NO_SYSTEM = "no_system_credential"
REASON_NO_USER = "no_user_credential"
REASON_NO_REPO = "no_repo_credential"

# 内部 mode 口径与选择器对齐：global(系统唯一来源) / repo(严格仓库级) / user。
# 对外同时接受 "system"（本任务书口径）作为 global 的别名。
MODE_GLOBAL = "global"
MODE_REPO = "repo"
MODE_USER = "user"

_REQUIRED_CONFIG = {MODE_GLOBAL: "system", MODE_REPO: "repo", MODE_USER: "user"}
_REASON_BY_MODE = {MODE_GLOBAL: REASON_NO_SYSTEM, MODE_REPO: REASON_NO_REPO,
                   MODE_USER: REASON_NO_USER}

BLOCKED_REASON_SCHEMA = "grape.blocked_reason.v1"
# 复用既有阻塞分类 kind（stall_observe.BLOCK_KIND_CONFIG）：缺配置类，UI 走同一套展示。
BLOCKED_KIND_MISSING_CONFIG = "missing_config"

_MAX_ERROR_ENTRIES = 5  # agent_tasks.errors 槽位既有保留口径（最多 5 条）

_GATE_LOG_INTERVAL_SEC = max(0.0, float(os.environ.get(
    "GRAPE_LLM_GATE_LOG_INTERVAL_SEC", "300") or "300"))
_GATE_LOG_CACHE_MAX = 4096
_GATE_LOG_CACHE: dict[tuple, float] = {}
_GATE_LOG_LOCK = threading.Lock()


def normalize_mode(mode: str) -> str:
    """对外 mode → 选择器 mode（``system`` 是 ``global`` 的别名，其余按 user）。"""
    m = str(mode or "").strip().lower()
    if m in ("global", "system"):
        return MODE_GLOBAL
    if m == "repo":
        return MODE_REPO
    return MODE_USER


def _engine_key(engine_type: str) -> str:
    """engine_type 归一：空值按 common（与选择器 ``_system_row`` 一致）。"""
    return str(engine_type or "").strip() or "common"


def _system_exists(engine_type: str, cache: dict | None = None) -> bool:
    """系统级凭据是否存在（engine 专属优先，其次 common）——与 selector 同序。"""
    et = str(engine_type or "").strip()
    key = ("sys", et)
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.runtime.agents.sandbox.llm_cred_selector import (
        system_credential_exists,
    )
    ok = system_credential_exists(et)
    if cache is not None:
        cache[key] = ok
    return ok


def _user_exists(user_id, engine_type: str, any_user: bool = False,
                 cache: dict | None = None) -> bool:
    key = ("user", str(user_id if user_id is not None else 0), str(engine_type or ""),
           bool(any_user))
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.runtime.agents.sandbox.llm_cred_selector import (
        user_credential_exists,
    )
    ok = user_credential_exists(user_id, engine_type or "common", any_user=any_user)
    if cache is not None:
        cache[key] = ok
    return ok


def _repo_exists(repo_key: str, engine_type: str, cache: dict | None = None) -> bool:
    key = ("repo", str(repo_key or ""), str(engine_type or ""))
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.runtime.agents.sandbox.llm_cred_selector import (
        repo_credential_exists,
    )
    ok = repo_credential_exists(repo_key, engine_type or "common")
    if cache is not None:
        cache[key] = ok
    return ok


def llm_available_for_task(cursor, user_id, engine_type: str = "",
                           mode: str = "user", repo_key: str = "",
                           cache: dict | None = None) -> tuple:
    """任务级 LLM 可用性：``(available, reason, source)``。

    - ``mode=system``/``global``：系统凭据（engine 专属或 common）存在即可用；
      缺失 → ``(False, "no_system_credential", "")``（全局 Provider 禁止回退用户级）。
    - ``mode=repo``：仓库凭据（engine 专属或 common）存在即可用；**不跨级回退** →
      缺失 ``no_repo_credential``。
    - ``mode=user``：用户凭据优先；无个人凭据时按选择器既有语义回退系统凭据，
      再保留旧 ``any_user`` 兜底（跨用户存量语义，不新造规则）；全都缺失 →
      ``no_user_credential``。

    ``cursor`` 仅保留签名兼容（表归 mgmt，读取经 mgmt.public）；``cache`` 是「一轮
    claim」内的 memo，避免同一 (user, engine, mode) 重复查库。
    """
    m = normalize_mode(mode)
    et = str(engine_type or "").strip()
    rk = str(repo_key or "").strip()
    key = ("llm", m, str(user_id if user_id is not None else 0), et, rk)
    if cache is not None and key in cache:
        return cache[key]

    if m == MODE_GLOBAL:
        result = ((True, "", "system") if _system_exists(et, cache)
                  else (False, REASON_NO_SYSTEM, ""))
    elif m == MODE_REPO:
        ok = False
        if rk:
            if et and _repo_exists(rk, et, cache):
                ok = True
            if not ok and _repo_exists(rk, "common", cache):
                ok = True
        result = (True, "", "repo") if ok else (False, REASON_NO_REPO, "")
    else:
        source = ""
        if et and _user_exists(user_id, et, cache=cache):
            source = "user"
        if not source and _user_exists(user_id, "common", cache=cache):
            source = "user"
        # 用户没有个人凭据 → 系统兜底（选择器既有语义，见模块 docstring）。
        if not source and _system_exists(et, cache):
            source = "system"
        # 旧 any_user 兜底：历史任务 user_id=0 / 无个人 key 时仍可跑。
        if not source and et and _user_exists(0, et, any_user=True, cache=cache):
            source = "user"
        if not source and _user_exists(0, "common", any_user=True, cache=cache):
            source = "user"
        result = (True, "", source) if source else (False, REASON_NO_USER, "")

    if cache is not None:
        cache[key] = result
    return result


def resolve_llm_scope(cursor, runtime_id, task_repo_key: str = "",
                      cache: dict | None = None) -> dict:
    """推导该任务的 LLM 范围：``{mode, repo_key, engine_type, provider_id}``。

    与 ``routes/runtime.py::_assemble_llm_credentials`` 的 ``provider_scope_resolve``
    段同源（顺序、回退都一致）：

    1. 引擎行 ``runtime_info.engine_type`` / ``provider_id``；
    2. Provider → 关联凭据 id（``contracts.sandbox_control``，mgmt 端口）；
    3. ``runtime_credentials.scope``：global → ``global``；repo → ``repo``
       （repo_key 用任务 repo_key，缺省用凭据登记仓库）；其它 → ``user``。

    读不到（无 provider / 无绑定 / 读失败）→ 按 ``user``（env 组装的兜底口径）。
    """
    rid = int(runtime_id or 0)
    ckey = ("scope", rid, str(task_repo_key or ""))
    if cache is not None and ckey in cache:
        return cache[ckey]
    out = {"mode": MODE_USER, "repo_key": "", "engine_type": "", "provider_id": ""}
    try:
        cursor.execute("SELECT COALESCE(runtime_info,'{}') FROM agent_runtimes WHERE id=?",
                       (rid,))
        row = cursor.fetchone()
        raw = (row[0] if row else "") or "{}"
        try:
            ri = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (ValueError, TypeError):
            ri = {}
        if isinstance(ri, dict):
            out["engine_type"] = str(ri.get("engine_type") or "")
            out["provider_id"] = str(ri.get("provider_id") or "")
    except Exception as exc:  # noqa: BLE001 - 推导失败退回 user（与 env 组装兜底一致）
        log.debug(f"llm_availability: runtime_info read failed runtime={rid}: {exc}")
    if not out["provider_id"]:
        if cache is not None:
            cache[ckey] = out
        return out
    cred_id = 0
    try:
        from src.domains.contracts import sandbox_control as _sc
        cred_id = int(_sc.sandbox_provider_credential_id(out["provider_id"]) or 0)
    except Exception as exc:  # noqa: BLE001 - Provider 未接线/跨域读失败 → user 模式
        log.debug(f"llm_availability: provider credential resolve failed "
                  f"provider={out['provider_id']}: {exc}")
        cred_id = 0
    if cred_id:
        try:
            cursor.execute("SELECT scope, repo_key FROM runtime_credentials WHERE id=?",
                           (cred_id,))
            srow = cursor.fetchone()
        except Exception as exc:  # noqa: BLE001
            log.debug(f"llm_availability: credential scope read failed cid={cred_id}: {exc}")
            srow = None
        scope = str((srow[0] if srow else "") or "").strip()
        if scope in (MODE_GLOBAL, MODE_REPO):
            out["mode"] = scope
            out["repo_key"] = str(task_repo_key or ((srow[1] if srow else "") or ""))
    if cache is not None:
        cache[ckey] = out
    return out


def _runtime_type(cursor, runtime_id, cache: dict | None = None) -> str:
    rid = int(runtime_id or 0)
    key = ("rt", rid)
    if cache is not None and key in cache:
        return cache[key]
    rt = ""
    try:
        cursor.execute("SELECT COALESCE(runtime_type,'') FROM agent_runtimes WHERE id=?",
                       (rid,))
        row = cursor.fetchone()
        rt = str((row[0] if row else "") or "").strip().lower()
    except Exception as exc:  # noqa: BLE001 - 读不到按非托管处理（不拦）
        log.debug(f"llm_availability: runtime_type read failed runtime={rid}: {exc}")
    if cache is not None:
        cache[key] = rt
    return rt


def task_requires_llm_env(cursor, runtime_id, cache: dict | None = None) -> bool:
    """该引擎的任务是否消费服务端注入的 LLM env（= 托管沙箱运行时）。

    判据：``agent_runtimes.runtime_type`` ∈ 托管集合（cloud/sandbox/...），或该引擎
    已绑定沙箱 Provider（``runtime_info.provider_id`` 非空，兼容老行 runtime_type
    未回写的形态）。本机 direct 引擎（host 上自带 LLM 配置）不消费 → 不拦。
    """
    rt = _runtime_type(cursor, runtime_id, cache)
    try:
        from src.domains.runtime.engine.provider_check import _is_managed_runtime
        if _is_managed_runtime(rt):
            return True
    except Exception as exc:  # noqa: BLE001 - 判定失败不拦（历史行为）
        log.debug(f"llm_availability: managed runtime check failed: {exc}")
    ctx = resolve_llm_scope(cursor, runtime_id, cache=cache)
    return bool(ctx.get("provider_id"))


















# ── claim 资格闸的短 TTL 缓存（评审 4）──────────────────────────────────────
# claim 在 db_lock 写事务内执行；LLM 判定会跨库读（agent_runtimes /
# runtime_credentials / mgmt 的 user/repo/system 凭据表），把跨库查询串进写锁会
# 放大锁持有时间（同进程其它请求全部排队）。同一 (runtime_id, user_id, repo_key)
# 的结论在短 TTL（默认 30s）内复用：配置变更最迟 30s 后自动生效，期间任务保持
# queued 不被消费，恢复语义不变（blocked 标记本身仍是幂等写）。
_LLM_GATE_TTL_SEC = max(0.0, float(os.environ.get("LLM_GATE_CACHE_TTL_SEC", "30") or "30"))
_GATE_DECISION_CACHE: dict = {}
_GATE_DECISION_LOCK = threading.Lock()
_GATE_DECISION_MAX = 4096












