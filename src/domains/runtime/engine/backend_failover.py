from __future__ import annotations

import os
import re

from src.kernel.config import log
from src.kernel.owner_db import owner_db
from src.domains.runtime.engine import backend_health
from src.domains.runtime.engine.backend_capability import (
    is_missing_cli_error,
    canonical_engine_type,
)
from src.domains.runtime.engine.finish_reason_terms import (
    FINISH_PROVIDER_EMPTY_RESPONSE,
    is_retriable_finish_reason,
)
from src.domains.runtime.engine.provider_check import (
    EMPTY_RESPONSE_REASON,
    classify_provider_response,
    is_empty_provider_response,
    is_engine_declared_empty_response,
)

#: 默认重派上限（实际值在调用期读 env，QA 复审 Optional：import 期求值会让
#: ``GRAPE_BACKEND_FAILOVER_MAX`` 运行期不可调、用例也验证不到上限）。
DEFAULT_FAILOVER_MAX = 2

_STARTUP_RE = re.compile(
    r"(engine\s+startup\s+failed|pre_exec\s+failed|spawn\s+failed|"
    r"failed\s+to\s+start\s+(?:the\s+)?engine|backend\s+(?:not\s+available|unavailable))",
    re.I)

_PRE_EXECUTION_RE = re.compile(
    r"^\s*(?:\[skill_mismatch\]|dependency\s+check\s+failed|"
    r"workspace\s+baseline|credential_\w+|platform_not_registered|empty_repo|"
    r"task\s+terminated\s+by\s+server)",
    re.I)
_ENGINE_EXECUTED_RE = re.compile(r"(engine\s+exit_code=|engine\s+errors:|no\s+done\s+event)", re.I)


def _failover_max() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_BACKEND_FAILOVER_MAX", DEFAULT_FAILOVER_MAX)))
    except (TypeError, ValueError):
        return DEFAULT_FAILOVER_MAX


def has_execution_evidence(text: str, exit_code=None) -> bool:
    s = str(text or "")
    if _PRE_EXECUTION_RE.search(s):
        return False
    if _ENGINE_EXECUTED_RE.search(s):
        return True
    try:
        return int(exit_code) >= 0
    except (TypeError, ValueError):
        return False


def is_backend_unavailable_error(text: str) -> bool:
    s = str(text or "")
    if not s:
        return False
    if is_missing_cli_error(s):
        return True
    return bool(_STARTUP_RE.search(s))


def _db():
    return owner_db("runtime")


def _lock():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        return db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db_lock
    return db_lock


def _runtime_name(runtime_id: int) -> str:
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _release_half_open(rid: int, text: str, exit_code) -> None:
    """按「引擎是否真实执行过」释放熔断/半开探活（非后端失败分支）。

    spawn 前的配置/业务失败没有验证后端可执行性，释放会误复活缺 CLI 引擎（R3）。
    """
    executed = has_execution_evidence(text, exit_code)
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            backend_health.note_claim_outcome(c, rid, backend_failed=False,
                                              executed=executed)
            d.commit()
    except Exception as e:
        log.debug(f"backend_failover: release half-open failed (runtime={rid}): {e}")


def handle_task_failure(task_id: str, task: dict | None, error, exit_code=-1,
                        error_kind: str = "") -> str:
    """在 fail_task 终态写入前处理后端不可用失败。

    ``error_kind`` 为收口已归一的引擎结构化分类码（如 ``provider_empty_response``），
    存在时优先于自由文本判据。

    返回：
    - ``requeued``：已 requeue（调用方跳过本次判死）；
    - ``already_requeued``：重复上报，任务已在 queued（调用方跳过）；
    - ``exhausted``：重派超上限，已记录诊断（调用方按 failed 判死并告警）；
    - ``not_backend``：非后端失败（调用方继续原链路）。
    """
    if not task:
        return "not_backend"
    rid = int(task.get("runtime_id") or 0)
    if not rid:
        return "not_backend"

    text = str(error or "")
    if is_retriable_finish_reason(error_kind) or \
            classify_provider_response(text).get("kind"):
        # provider 空内容不是引擎不可用（引擎侧健康正常）→ 不熔断引擎，
        # 走独立恢复通道：按 checkpoint 续跑 / 回队重试，保留已完成工具工作。
        # 引擎真实执行过的证据同样要释放半开探活（与非后端失败分支同口径）。
        _release_half_open(rid, text, exit_code)
        return _handle_provider_empty_failover(
            task_id, task, text, error_kind=error_kind)
    if not is_backend_unavailable_error(text):
        # 非后端失败：只有「引擎真实执行过」的证据才释放熔断。spawn 前的
        # skill_mismatch / prompt 为空 / skill 未配置 / workspace baseline /
        # credential_* 等失败没有验证后端可执行性，释放会误复活缺 CLI 引擎（R3）。
        _release_half_open(rid, text, exit_code)
        return "not_backend"

    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status, attempts, event_seq, pool_tag, pool_agent_type, agent_type "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception as e:
        log.warning(f"backend_failover: load task {task_id} failed: {e}")
        return "not_backend"
    if not row:
        return "not_backend"
    status, attempts, _event_seq, _pool_tag, _pool_agent_type, _agent_type = row
    if status == "queued":
        return "already_requeued"
    if status != "running":
        return "not_backend"

    engine = _runtime_name(rid) or str(task.get("engine_name_snapshot") or "") or "-"
    reason = text[:500]
    attempts = int(attempts or 0)
    max_attempts = _failover_max()

    # 先熔断故障 runtime（无论是否还能重派，故障实例都不应继续吞任务）
    circuit = backend_health.note_backend_failure(rid, reason)
    if attempts >= max_attempts:
        _append_error(task_id, {
            "error_code": "BACKEND_UNAVAILABLE_EXHAUSTED",
            "attempts": attempts,
            "max": max_attempts,
            "runtime_id": rid,
            "engine": canonical_engine_type(engine) or engine,
            "reason": reason[:240],
            "note": "backend unavailable and failover attempts exhausted; task will be failed",
        })
        log.warning(
            f"BACKEND_FAILOVER_EXHAUSTED: task_id={task_id} runtime_id={rid} engine={engine} "
            f"attempts={attempts}/{max_attempts} reason={reason[:240]}")
        return "exhausted"

    # 未超上限：requeue 回池，由健康同类型实例认领；故障实例已熔断。
    if not _requeue_with_recheck(task_id, "backend_failover"):
        return "not_backend"
    _append_error(task_id, {
        "error_code": "BACKEND_UNAVAILABLE_FAILOVER",
        "attempt": attempts + 1,
        "max": max_attempts,
        "runtime_id": rid,
        "engine": canonical_engine_type(engine) or engine,
        "reason": reason[:240],
        "note": "requeued to another healthy runtime; failed runtime circuit-opened",
    })
    log.info(
        f"BACKEND_FAILOVER_REQUEUE: task_id={task_id} runtime_id={rid} engine={engine} "
        f"attempt={attempts + 1}/{max_attempts} "
        f"circuit_open_until={circuit.get('circuit_open_until', '')}")
    return "requeued"


def structured_empty_kind(task_errors) -> str:
    """error 帧中是否存在 provider 空响应的结构化分类码；无则空串。

    同批帧可能先带其它分类码（如上下文超限）再带空响应，按首帧顺序取码会漏掉
    空响应形态——凡任一帧声明 ``provider_empty_response``，该批上报即属该形态。
    """
    kinds = set()
    for entry in task_errors or []:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("error_kind") or "").strip().lower()
        if kind:
            kinds.add(kind)
    return FINISH_PROVIDER_EMPTY_RESPONSE if FINISH_PROVIDER_EMPTY_RESPONSE in kinds else ""


def provider_empty_response_text(task_errors, result_text: str = "") -> str:
    """从 complete 上报的 error 帧提取 provider 空响应的结构化证据（Issue #6445）。

    证据只取引擎一手信号：带 ``error_kind=provider_empty_response`` 的帧，或同时
    带引擎 provider 错误标记与空内容指纹的帧。``result_text`` 是 agent 自述的进度
    叙述，可能复述「empty response」等讨论文本，不参与判定。命中才返回答疑文本，
    否则空串——complete 分支据此决定是否接入恢复决策，正常结论不误伤。
    """
    for entry in task_errors or []:
        if not isinstance(entry, dict):
            # 文本帧无结构化分类码，不能单独证明引擎自报空响应。
            continue
        msg = str(entry.get("message") or entry.get("error") or "")
        if str(entry.get("error_kind") or "").strip().lower() \
                == FINISH_PROVIDER_EMPTY_RESPONSE:
            # 分类码即引擎判定结果；message 被截断/改写不影响归类，补标准指纹供
            # 下游同一分类器保留可读原因。
            if not is_empty_provider_response(msg):
                msg = (msg + " " + EMPTY_RESPONSE_REASON).strip()
            return msg
        if is_engine_declared_empty_response(msg):
            return msg
    return ""


def recover_provider_empty_on_complete(task_id: str, task: dict | None,
                                       exit_code=1, task_errors=None,
                                       result_text: str = "",
                                       structured_kind: str = "") -> str:
    """complete 分支接入 provider 空响应恢复决策（Issue #6445）。

    带 assistant 文本的空响应整轮失败（exit!=0）走 complete_task，此前不会被
    failover 接管而直接判死，已完成工具工作随之丢弃。这里复用 fail 分支同一
    ``handle_task_failure`` 决策：回队重试/按 checkpoint 续跑，预算耗尽才判死。
    ``structured_kind`` 为收口已归一的 ``failure_info.error_kind``；缺省从帧里的
    ``error_kind`` 取，均无时才看引擎 provider 错误标记 + 空内容指纹。返回
    ``requeued`` / ``already_requeued`` / ``exhausted`` / ``not_backend``。
    """
    coded = str(structured_kind or "").strip().lower() \
        or structured_empty_kind(task_errors)
    if coded and coded != FINISH_PROVIDER_EMPTY_RESPONSE:
        return "not_backend"
    text = provider_empty_response_text(task_errors, result_text)
    if not coded and not text:
        return "not_backend"
    return handle_task_failure(task_id, task, text, exit_code,
                               error_kind=coded)


def _engine_label(rid: int, task: dict) -> str:
    engine = _runtime_name(rid) or str(task.get("engine_name_snapshot") or "") or "-"
    try:
        return canonical_engine_type(engine) or engine
    except Exception:
        return engine


def _requeue_with_recheck(task_id: str, label: str) -> bool:
    """回队并复检是否到达 queued（两条恢复通道共用同一序列）。

    复检查询异常按已回队处理：查询失败不等于回队失败，此时宁可让调用方按
    已回队收口，也不谎报未回队再走一次判死。
    """
    from src.domains.runtime.engine.transient_retry import _do_requeue
    _do_requeue(task_id)
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception as e:
        log.debug(f"{label}: requeue recheck failed (task={task_id}): {e}")
        return True
    if row and row[0] == "queued":
        return True
    log.warning(f"{label}: requeue task {task_id} did not reach queued "
                f"(status={row[0] if row else 'vanished'})")
    return False


def _provider_empty_task_state(task_id: str) -> tuple[str, int] | None:
    """取数：任务当前状态与 attempts；任务不存在或查询失败返回 None。"""
    try:
        with _lock():
            row = _db().cursor().execute(
                "SELECT status, attempts FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
    except Exception as e:
        log.warning(f"backend_failover: load task {task_id} failed: {e}")
        return None
    if not row:
        return None
    return str(row[0] or ""), int(row[1] or 0)


def _provider_empty_tool_count(task_id: str, attempts: int) -> int:
    """取数：本执行代次已完成的工具调用数；读取失败按 0 起算。

    计数按 ``agent_tasks.attempts`` 代次隔离——上一轮落盘值不是本轮进度。
    """
    try:
        from src.domains.runtime.engine.checkpoint import last_tool_count
        return last_tool_count(task_id, attempt=attempts)
    except Exception as e:  # noqa: BLE001 - 计数读取失败按 0 起算
        log.debug(f"backend_failover: provider empty tool count skipped (task={task_id}): {e}")
        return 0


def _observe_provider_empty(task_id: str, text: str, engine: str,
                            tool_count: int, decision: dict) -> None:
    """观测：登记计数器与固定签名 ERROR 日志（恢复主链路不因观测失败中断）。

    调用方已确认任务处于 running，重复/迟到上报不是一次新的空响应；outcome 取
    决策结果，回队与耗尽在指标上可区分。
    """
    try:
        from src.kernel import provider_empty_metrics
        provider_empty_metrics.record_provider_empty_response(
            text, task_id=task_id, engine=engine, tool_count=tool_count,
            outcome="requeued" if decision["recover"] else "exhausted")
    except Exception as e:  # noqa: BLE001 - 观测失败不阻断恢复主链路
        log.debug(f"backend_failover: provider empty observability failed (task={task_id}): {e}")


def _note_provider_empty_exhausted(task_id: str, rid: int, engine: str, text: str,
                                   attempts: int, max_attempts: int,
                                   tool_count: int) -> str:
    """留痕：预算耗尽写诊断条目，交回判死链路。"""
    _append_error(task_id, {
        "error_code": "PROVIDER_EMPTY_RESPONSE_EXHAUSTED",
        "attempts": attempts, "max": max_attempts,
        "runtime_id": rid, "engine": engine, "tool_count": tool_count,
        "reason": text[:240],
        "note": "provider returned no content; retry budget exhausted; task will be failed",
    })
    log.warning(
        f"PROVIDER_EMPTY_RESPONSE_EXHAUSTED: task_id={task_id} runtime_id={rid} "
        f"engine={engine} attempts={attempts}/{max_attempts} "
        f"tool_count={tool_count} reason={text[:240]}")
    return "exhausted"


def _requeue_provider_empty(task_id: str, rid: int, engine: str, text: str,
                            attempts: int, max_attempts: int, tool_count: int,
                            decision: dict) -> str:
    """留痕：回队续跑（不熔断引擎）后写诊断条目。"""
    if not _requeue_with_recheck(task_id, "backend_failover provider-empty"):
        return "not_backend"
    _append_error(task_id, {
        "error_code": "PROVIDER_EMPTY_RESPONSE_REQUEUE",
        "attempt": attempts + 1, "max": max_attempts,
        "runtime_id": rid, "engine": engine, "tool_count": tool_count,
        "resume_from_checkpoint": bool(decision["resume_from_checkpoint"]),
        "reason": text[:240],
        # resume_from_checkpoint 是决策标注（是否按快照续跑），不是「已续跑」回执。
        "note": "provider returned no content; requeued to another healthy runtime; "
                + ("decision: resume from checkpoint" if decision["resume_from_checkpoint"]
                   else "decision: retry from scratch"),
    })
    log.warning(
        f"PROVIDER_EMPTY_RESPONSE_REQUEUE: task_id={task_id} runtime_id={rid} "
        f"engine={engine} attempt={attempts + 1}/{max_attempts} "
        f"tool_count={tool_count} "
        f"resume_from_checkpoint={decision['resume_from_checkpoint']}")
    return "requeued"


def _handle_provider_empty_failover(task_id: str, task: dict, text: str,
                                    error_kind: str = "") -> str:
    """provider 空内容的恢复通道（不熔断引擎）：取数 → 决策 → 观测 → 留痕。

    重试预算内回队续跑，已有完成的 ``tool_count`` 时显式从 checkpoint 续跑；
    预算耗尽才交回判死链路。``error_kind`` 为收口已归一的引擎分类码，存在时
    以其为准。返回 ``requeued`` / ``already_requeued`` / ``exhausted`` /
    ``not_backend``。
    """
    if not (is_retriable_finish_reason(error_kind)
            or is_retriable_finish_reason(
                classify_provider_response(text).get("kind"))):
        # 无结构化分类码且非引擎自报空内容：不属于本恢复通道，由调用方继续判死链路。
        return "not_backend"
    rid = int(task.get("runtime_id") or 0)
    state = _provider_empty_task_state(task_id)
    if state is None:
        return "not_backend"
    status, attempts = state
    if status == "queued":
        return "already_requeued"
    if status != "running":
        return "not_backend"

    tool_count = _provider_empty_tool_count(task_id, attempts)
    max_attempts = _failover_max()
    from src.domains.runtime.engine.recovery import provider_empty_recovery_decision
    decision = provider_empty_recovery_decision(attempts, max_attempts, tool_count)
    engine = _engine_label(rid, task)
    _observe_provider_empty(task_id, text, engine, tool_count, decision)
    if not decision["recover"]:
        return _note_provider_empty_exhausted(
            task_id, rid, engine, text, attempts, max_attempts, tool_count)
    return _requeue_provider_empty(
        task_id, rid, engine, text, attempts, max_attempts, tool_count, decision)


def _append_error(task_id: str, entry: dict) -> None:
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error
        _append_task_error(task_id, entry)
    except Exception as e:
        log.warning(f"backend_failover: append task error failed for {task_id}: {e}")