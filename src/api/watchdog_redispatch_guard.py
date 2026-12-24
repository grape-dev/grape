"""watchdog 重派守卫（Issue #4334）。

背景：#3888 在 grape-skills 已完成实现并经 qa 双轮通过（pipeline seq
84098 / 84137），watchdog 仍以空 context 重复派发 coding 三次。根因是重派
决策链路只判「任务是否有交棒证据」，没有回读目标 Issue 的流水线终态与外部
阻塞标记，也没有对同一 Issue 的自动重派做频次上限。

本模块把三类保护收敛到一处，供 A2A 终态门禁（``a2a_terminal_guard``）与
巡检补偿器（``patrol_compensate``）复用：

1. 终态预检：目标 Issue 的最新 pipeline 终态（completed / qa-passed）或
   external-block 标记命中 → 跳过本次 coding 重派，并记录判据来源；
2. 频次上限：同一 Issue 的 watchdog 自动重派在时间窗内超过上限 → 拦截留痕；
3. context 保护：重派 payload 必须携带原 context，空 context 先回填原事件
   结论，仍为空则拦截，禁止空 context 覆盖既有产物。

所有判定数据源均 best-effort：查询异常/无记录一律按「未命中」放行，保持
既有派发行为（保守放行优于误杀正常单据）。跳过/拦截统一写入
``event_skipped`` 结构化审计（reason + detail 含判据来源），并有对应日志。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.issue_ident import is_native_issue_ident, normalize_issue_ident
from src.api.pipeline_constants import (
    PAUSED_ISSUE_STATUSES,
    QA_INFRA_ERROR_RETRY_REASON,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    TERMINAL_ISSUE_STAGES,
    TERMINAL_TASK_STATUSES,
)

PIPELINE_TERMINAL_REASON = "watchdog_redispatch_terminal"
DELIVERY_TERMINAL_REASON = "watchdog_redispatch_delivered"
REDISPATCH_LIMIT_REASON = "watchdog_redispatch_limit"
CONTEXT_EMPTY_REASON = "redispatch_context_empty"
# Issue #6133：最新 QA 段为 infra 中断（SIGHUP/sandbox_evict/exit_code=-1）时，
# 应重试 QA，而不是把 coding 当作整改重派。``QA_INFRA_ERROR_RETRY_REASON`` /
# ``QA_VERDICT_INFRA_ERROR`` 单源定义于 src.api.pipeline_constants。

# external-block 标记的可读写法（标签或 payload 标记值均按归一化匹配）。
EXTERNAL_BLOCK_MARKERS = ("external-block", "external_block", "externalblock")

# 判定「这是 watchdog/自动重派」的 payload/context 标记。
REDISPATCH_MARKERS = ("redispatch", "redispatch_of", "redispatch_mode", "_reissue",
                      "watchdog_redispatch")
REDISPATCH_CONTEXT_MARKERS = ("compensated_by=patrol", "watchdog_redispatch")

# watchdog 专属来源标记：人工重派（events.py ``mark_event_redispatch_of``）只写
# ``redispatch_of``（整数源 seq），不得计入 watchdog 频次上限，也不得触发
# watchdog 终态/context 守卫。来源区分见 ``is_watchdog_redispatch_payload``。
WATCHDOG_REDISPATCH_MODES = ("watchdog", "auto_redispatch", "patrol")
WATCHDOG_MARKER_KEYS = ("watchdog_redispatch", "_reissue")

# Policy bound (B2 remediation): limit=3 attempts / window=1800s is a
# conservative operational cap for automated watchdog redispatch storms.
# <undecided: needs measured watchdog redispatch frequency distribution and
# human response latency before final tuning — registered on the pending
# decision list for PR !2290>; both values stay env-overridable via
# WATCHDOG_REDISPATCH_LIMIT / WATCHDOG_REDISPATCH_WINDOW_SECONDS.
DEFAULT_REDISPATCH_LIMIT = int(os.environ.get("WATCHDOG_REDISPATCH_LIMIT", "3"))
DEFAULT_REDISPATCH_WINDOW_SECONDS = int(
    os.environ.get("WATCHDOG_REDISPATCH_WINDOW_SECONDS", "1800"))


# Bounded recent-payload scan (B2 remediation): the caller applies the
# 1800s window filter to the returned rows, so the 50 most recent dispatch
# payloads per issue leave ample margin for a 3-attempts-per-window check
# while capping the worst-case query cost.
_REDISPATCH_PAYLOAD_QUERY_LIMIT = 50

_TERMINAL_STATUSES = set(TERMINAL_TASK_STATUSES) | set(PAUSED_ISSUE_STATUSES)
_TERMINAL_STAGES = set(TERMINAL_ISSUE_STAGES) | set(PAUSED_ISSUE_STATUSES)


def _norm_marker(raw) -> str:
    return str(raw or "").strip().lower().replace("_", "-")


def _marker_hit(value) -> bool:
    norm = _norm_marker(value)
    return bool(norm) and norm in {_norm_marker(m) for m in EXTERNAL_BLOCK_MARKERS}


def _labels_external_block(labels) -> str:
    """标签里是否带 external-block；返回命中的归一标签（未命中返回空串）。

    复用 ``a2a_terminal_guard.normalize_labels``，避免与 #2816 终态门禁的标签
    归一逻辑各写一套（QA 复审 Standards：重复代码）。
    """
    if not labels:
        return ""
    from src.api.a2a_terminal_guard import normalize_labels
    for item in normalize_labels(labels):
        if _marker_hit(item):
            return item
    return ""


def detect_external_block(payload=None, carried_context=None, labels=()) -> dict:
    """从标签 / payload / carried_context 识别外部阻塞标记。

    返回 ``{"hit": bool, "source": str, "marker": str}``。``source`` 指向命中
    判据来源（``issue.label`` / ``payload.*`` / ``carried_context.*``），供审计。
    """
    label = _labels_external_block(labels)
    if label:
        return {"hit": True, "source": "issue.label", "marker": label}
    for container, source in ((payload, "payload"), (carried_context, "carried_context")):
        if not isinstance(container, dict):
            continue
        for key in ("external_block", "external-block", "blocked_by_external",
                    "external_status", "external_blocked"):
            if key not in container:
                continue
            raw = container.get(key)
            if raw is True:
                return {"hit": True, "source": f"{source}.{key}", "marker": "true"}
            if _marker_hit(raw) or str(raw or "").strip().lower() in (
                    "1", "true", "yes", "on", "blocked", "external-block"):
                return {"hit": True, "source": f"{source}.{key}",
                        "marker": str(raw).strip()}
    return {"hit": False, "source": "", "marker": ""}


def is_redispatch_payload(payload) -> bool:
    """payload/context 是否声明为重派（宽口径，含人工重派标记）。"""
    if not isinstance(payload, dict):
        return False
    for key in REDISPATCH_MARKERS:
        if payload.get(key):
            return True
    # patrol 补偿器以 compensated_by 标记重派（值形如 ``patrol:<task>:<ts>``）。
    compensated_by = str(payload.get("compensated_by") or "").lower()
    if "patrol" in compensated_by or "watchdog" in compensated_by:
        return True
    context = str(payload.get("context") or "").lower()
    return any(marker in context for marker in REDISPATCH_CONTEXT_MARKERS)


def is_watchdog_redispatch_payload(payload) -> bool:
    """payload/context 是否来自 watchdog/巡检自动重派（严格口径）。

    ``events.py`` 的人工重派（``mark_event_redispatch_of``）只写 ``redispatch_of``，
    因此这里不把单独的 ``redispatch_of`` 视为 watchdog 来源——否则人工重派会被
    计入 watchdog 频次上限并触发重派守卫（QA 复审 Spec 口径偏差）。
    """
    if not isinstance(payload, dict):
        return False
    mode = _norm_marker(payload.get("redispatch_mode"))
    if mode:
        return mode in {_norm_marker(m) for m in WATCHDOG_REDISPATCH_MODES}
    if any(payload.get(key) for key in WATCHDOG_MARKER_KEYS):
        return True
    compensated_by = str(payload.get("compensated_by") or "").lower()
    if "patrol" in compensated_by or "watchdog" in compensated_by:
        return True
    context = str(payload.get("context") or "").lower()
    return any(marker in context for marker in REDISPATCH_CONTEXT_MARKERS)


def _parse_ts(value):
    """复用 a2a_dispatch_guard._parse_ts（存储层时间口径唯一实现）。"""
    from src.api.a2a_dispatch_guard import _parse_ts as _shared_parse_ts
    return _shared_parse_ts(value)


def _event_issue_ref(issue_number) -> str:
    """归一为 ``#N`` 事件 issue_id（与 qa_gate / a2a 历史落库形态对齐）。"""
    num = normalize_issue_ident(issue_number)
    return f"#{num}" if num else ""


def _resolve_scene_key(repo_key: str, issue_number):
    """Issue 当前流水线场景键；解析异常返回 None（调用方按放行处理）。

    复用 ``qa_gate._issue_scene_key``，与 ``latest_qa_event`` 的场景口径保持一致。
    """
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return None
    try:
        from src.domains.runtime.qa_gate import _issue_scene_key
        return _issue_scene_key(repo_key, num)
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] scene resolve failed "
                  f"repo={repo_key} issue=#{num}: {exc}")
        return None


# 段查询的规范列序（固定 9 列）。所有回退形态都归一到该列序后再提供给
# ``evaluate_pipeline_terminal``，避免按元组长度/下标解包时列错位（QA 复审）。
def _canonical_segment_row(row) -> tuple:
    """把任一回退形态的行归一到固定 9 列列序。

    旧库逐级回退的列集：
    - 9 列：``seq, agent_type, status, result, structured_output, created_at,
      exit_code, failure_info, duration``（原样）；
    - 8 列：缺 ``failure_info``（``duration`` 在第 8 位）；
    - 7 列：缺 ``structured_output`` / ``failure_info``（``created_at`` 在第 5 位，
      ``exit_code`` / ``duration`` 紧随其后）；
    - 5 列：纯文本（仅 ``seq, agent_type, status, result, created_at``）。
    缺少的列一律补 ``None``，保证消费端 ``last[4]/last[6]/last[7]/last[8]``
    稳定命中 ``structured_output/exit_code/failure_info/duration``。
    """
    r = tuple(row or ())
    n = len(r)
    if n >= 9:
        return r
    if n == 8:
        # (…, structured_output, created_at, exit_code, duration) → 补 failure_info
        return r[:7] + (None, r[7])
    if n == 7:
        # (seq, agent, status, result, created_at, exit_code, duration)
        return r[:4] + (None, r[4], r[5], None, r[6])
    if n >= 5:
        # (seq, agent, status, result, created_at)
        return r[:4] + (None, r[4], None, None, None)
    return r


def _query_segment_rows(repo_key: str, issue_number, scene_id=None,
                        default_scene: bool = False) -> list[tuple]:
    """同 Issue 同一流水线（scene_id）的 a2a_event 段，按 seq 升序。

    返回列固定为 9 列（Issue #6133 扩展）：
    ``seq, agent_type, status, result, structured_output, created_at,
    exit_code, failure_info, duration``。旧库缺列时逐级回退，但每级结果都经
    :func:`_canonical_segment_row` 归一，始终维持该 9 列列序（前 6 列保持历史
    列序，回归测试的 6 元组仍兼容），结构化证据供 QA infra 归一化使用。
    ``scene_id`` 为空/``default`` 时并入历史空场景事件（与
    ``qa_gate.latest_qa_event`` 的 default_scene 口径一致），避免跨流水线旧段
    被当成本次终态（QA 复审 Spec：终态查询须按 pipeline/scene 收敛）。
    """
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return []
    where = "repo_key=? AND issue_id IN (?, ?) AND event_type=?"
    params: list = [repo_key, f"#{num}", num, "a2a_event"]
    if scene_id is not None:
        if default_scene:
            where += " AND (scene_id=? OR scene_id='' OR scene_id IS NULL)"
        else:
            where += " AND scene_id=?"
        params.append(scene_id)
    # 旧库缺列时逐级回退：full(9 列) → 无 failure_info(8 列) → 无 structured(7 列)
    # → 纯文本 5 列。结论仍可按文本判定，不因读列失败整段丢失。
    _selects = (
        "seq, agent_type, status, result, structured_output, created_at, "
        "exit_code, failure_info, duration",
        "seq, agent_type, status, result, structured_output, created_at, "
        "exit_code, duration",
        "seq, agent_type, status, result, created_at, exit_code, duration",
        "seq, agent_type, status, result, created_at",
    )
    try:
        from src.domains.runtime import public as _runtime_public
        for _select in _selects:
            try:
                _rows = _runtime_public.query_events_any(
                    _select, where=where, params=tuple(params), order_by="seq ASC")
                return [_canonical_segment_row(_row) for _row in _rows]
            except Exception as _qe:
                log.debug(f"[watchdog-redispatch] segment select fallback "
                          f"({_select}): {_qe}")
        return []
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] segment query failed "
                    f"repo={repo_key} issue=#{num} scene={scene_id}: {exc}")
        return []


def load_issue_terminal_inputs(repo_key: str, issue_number) -> dict:
    """读取 Issue status/stage（best-effort，查询失败按空串）。"""
    status = stage = ""
    try:
        from src.api.session_store import get_issue_status
        status = (get_issue_status(repo_key, _event_issue_ref(issue_number)) or "").strip()
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] issue status read failed: {exc}")
    try:
        from src.api.session_store import get_issue_stage
        stage = str((get_issue_stage(repo_key, _event_issue_ref(issue_number)) or {})
                    .get("stage") or "").strip()
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] issue stage read failed: {exc}")
    return {"status": status, "stage": stage}


def evaluate_pipeline_terminal(status: str = "", stage: str = "",
                               segments=None, external_block: dict | None = None) -> dict:
    """纯判定：目标 Issue 是否已完成（流水线终态 / qa 通过 / 外部阻塞）。

    ``segments`` 为按 seq 升序的段列表，前 6 列固定为
    ``(seq, agent_type, status, result, structured_output, created_at)``；
    Issue #6133 扩展 3 列 ``exit_code, failure_info, duration``（旧库/调用方
    仅给 6 列时按长度兜底）。``qa-passed`` 判据：最新流水线段由 qa 产出，且复用
    ``qa_gate.evaluate_qa_conclusion`` 判定为 pass。仅 status=completed 不足以
    判通过——QA 打回（文本「不通过」或 ``next_step=a2a_coding``）同样是
    completed，必须继续允许 coding 返工重派（QA 复审 Spec 高优）。

    QA 段 infra 中断（Issue #6133）必须在 issue.status/stage 终态短路**之前**判定：
    ``event_pipeline._fail_event`` 会把 QA 失败回写 ``issue.status=failed``，
    若先按终态返回，``qa_infra_error``/patrol retry_qa 留痕将永远不可达。
    """
    block = external_block if isinstance(external_block, dict) else {}
    if block.get("hit"):
        return {"terminal": True, "reason": "external_block",
                "criteria_source": block.get("source") or "external_block",
                "external_block": True, "qa_passed": False,
                "matched_marker": block.get("marker") or ""}

    # 先判定最新 QA 段（含 infra），再进入终态短路。
    rows = [r for r in (segments or []) if r]
    last = rows[-1] if rows else None
    last_agent = str(last[1] or "").strip().lower() if last is not None else ""
    last_status = str(last[2] or "").strip() if last is not None else ""
    last_verdict = "unknown"
    if last is not None and last_agent == "qa":
        last_result = last[3] if len(last) > 3 else ""
        last_structured = _payload_dict(last[4]) if len(last) > 4 and last[4] else None
        last_exit = last[6] if len(last) > 6 else None
        last_failure = _payload_dict(last[7]) if len(last) > 7 and last[7] else {}
        last_duration = last[8] if len(last) > 8 else None
        try:
            from src.domains.runtime.qa_gate import evaluate_qa_conclusion
            _eval = evaluate_qa_conclusion(
                last_status, last_result or "", structured=last_structured,
                failure_info=last_failure, exit_code=last_exit,
                duration=last_duration)
            last_verdict = _eval.get("verdict") or "unknown"
        except Exception as exc:
            log.warning(f"[watchdog-redispatch] qa conclusion classify failed "
                        f"seq={last[0]}: {exc}")
        if last_verdict == QA_VERDICT_INFRA_ERROR:
            # Issue #6133：QA 会话被基础设施中断，非审查不通过——
            # 允许重试 QA，不得据此把 coding 作为整改重派。
            return {"terminal": False, "reason": "",
                    "criteria_source": f"pipeline.segment.seq={last[0]}",
                    "external_block": False, "qa_passed": False,
                    "matched_marker": f"qa:{last_status}",
                    "qa_infra_error": True}

    status = str(status or "").strip()
    stage = str(stage or "").strip()
    if status in _TERMINAL_STATUSES:
        return {"terminal": True, "reason": "completed",
                "criteria_source": "issue.status", "external_block": False,
                "qa_passed": False, "matched_marker": status}
    if stage in _TERMINAL_STAGES:
        return {"terminal": True, "reason": "completed",
                "criteria_source": "issue.stage", "external_block": False,
                "qa_passed": False, "matched_marker": stage}

    if (last is not None and last_agent == "qa"
            and last_verdict in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX)):
        return {"terminal": True, "reason": "qa_passed",
                "criteria_source": f"pipeline.segment.seq={last[0]}",
                "external_block": False, "qa_passed": True,
                "matched_marker": f"qa:{last_status}"}
    return {"terminal": False, "reason": "", "criteria_source": "",
            "external_block": False, "qa_passed": False, "matched_marker": ""}


# ── Issue #6587：failed 终态化前的未消费产物守卫与基础设施失败识别 ──

# 未消费产物：任务节点有可被下游/用户消费的产出但尚未消费。命中时收割只挂起，
# 不把单据终态化 failed（#1090：QA 复审被 sandbox_evict 杀掉后 coding 已出的新 head
# 无人复审，整单落 failed）。
UNCONSUMED_ARTIFACT_REASON = "unconsumed_artifacts"
UNREVIEWED_HEAD_REASON = "unreviewed_new_head"
UNPROCESSED_REVIEW_REASON = "unprocessed_review"

# 基础设施失败：与引擎业务失败区分——沙箱驱逐/宿主 OOM/外部 SIGKILL 属环境故障，
# 可有限重派，不得直接计入单据 failed。
INFRA_EVICT_CAUSE = "sandbox_evict"
_INFRA_EVICTION_ERROR_TYPES = frozenset(
    {"sandboxevicted", "unknowntermination", "daemonshutdown"})
# 归因文本证据（error_type/结构化 cause 缺失时按 message/cause/result 文本兜底）。
_INFRA_EVICTION_MARKS = (
    "sandbox_evict", "sandbox evict", "sandboxevicted", "sandbox evicted",
    "suspected oom", "oom-killer", "oom_reaper", "oom_killed", "oom killed",
    "out of memory", "killed by sigkill", "cause=sandbox_evict",
    "cause=unknown_termination", "host shutdown", "host_shutdown",
)
# 独立成词的 OOM：不把 room/boom/zoom 等业务文本误判为宿主 OOM。
_OOM_WORD_RE = re.compile(r"(?<![a-z])oom(?![a-z])")


def classify_infra_failure(failure_info=None, exit_code=None, result="") -> dict:
    """判定失败是否为 sandbox_evict / OOM 类基础设施故障。

    返回 ``{"infra": bool, "cause": str, "evidence": str}``。证据优先级：
    结构化 ``error_type``（SandboxEvicted 等）与 OOM 文本 > 其余驱逐文本标记 >
    裸 ``exit_code=-9``（外部 SIGKILL；执行器自超时杀自带 ``cause=task_timeout``，
    不会落到终态化路径的裸 -9 判定）。
    """
    info = failure_info if isinstance(failure_info, dict) else {}
    error_type = str(info.get("error_type") or "").strip().lower()
    message = str(info.get("message") or "")
    cause_text = str(info.get("cause") or "")
    text = " ".join((message, cause_text, str(result or ""))).lower()

    # 执行器自身的超时杀（自带 cause=task_timeout）是业务超时，不是沙箱驱逐。
    if "cause=task_timeout" in text or error_type == "timeouterror":
        return {"infra": False, "cause": "", "evidence": ""}
    if error_type in _INFRA_EVICTION_ERROR_TYPES or _OOM_WORD_RE.search(text) \
            or "out of memory" in text:
        # OOM 证据优先于通用驱逐归类（同一次驱逐常同时带 SandboxEvicted 与 OOM 线索）。
        if _OOM_WORD_RE.search(text) or "out of memory" in text:
            return {"infra": True, "cause": "oom", "evidence": "text:oom"}
        return {"infra": True, "cause": INFRA_EVICT_CAUSE,
                "evidence": f"error_type={info.get('error_type')}"}
    for mark in _INFRA_EVICTION_MARKS:
        if mark in text:
            cause = "oom" if "oom" in mark or "out of memory" in mark else INFRA_EVICT_CAUSE
            return {"infra": True, "cause": cause, "evidence": f"text:{mark}"}

    code = exit_code
    if code is None:
        try:
            code = int(info.get("exit_code"))
        except (TypeError, ValueError):
            code = None
    if code == -9:
        return {"infra": True, "cause": "sigkill", "evidence": "exit_code=-9"}
    return {"infra": False, "cause": "", "evidence": ""}


def _qa_segment_verdict(row) -> str:
    """对一条 QA 流水线段做结论归一（pass / 其它），复用 qa_gate 单源判定。"""
    try:
        from src.domains.runtime.qa_gate import evaluate_qa_conclusion
        structured = _payload_dict(row[4]) if len(row) > 4 and row[4] else None
        exit_code = row[6] if len(row) > 6 else None
        failure_info = _payload_dict(row[7]) if len(row) > 7 and row[7] else {}
        duration = row[8] if len(row) > 8 else None
        return str(evaluate_qa_conclusion(
            row[2], row[3] if len(row) > 3 else "", structured=structured,
            failure_info=failure_info, exit_code=exit_code,
            duration=duration).get("verdict") or "")
    except Exception as exc:  # noqa: BLE001 - 判定失败按非 pass（保守不放行终态）
        log.warning(f"[watchdog-redispatch] qa verdict classify failed seq={row[0]}: {exc}")
        return ""


def detect_unconsumed_artifacts(repo_key: str, issue_number,
                                status: str = "", stage: str = "") -> dict:
    """收割前校验：单据是否仍有未被消费的产出。

    命中两类：
    - ``unprocessed_review``：单据停在 ``pending_review``（有已交付 PR 待人工/QA 处理）；
    - ``unreviewed_new_head``：最近一次 coding 完成产出的 head 晚于最近一次**通过**的
      QA 复审（QA 失败/打断不算消费）。#1090 的 QA 被 sandbox_evict 杀掉即属此类。
      仅在线路本就含 QA 段时判定（无 QA 节点的场景不因缺少复审而永久挂起）。

    纯 DB 读、best-effort：场景解析失败/查询异常一律按未命中放行（保守，不误挂起）。
    返回 ``{"hit": bool, "reason": str, "detail": str}``。
    """
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return {"hit": False, "reason": "", "detail": ""}
    status = str(status or "").strip()
    stage = str(stage or "").strip()
    if status == "pending_review" or stage == "pending_review":
        return {"hit": True, "reason": UNPROCESSED_REVIEW_REASON,
                "detail": f"status={status or '-'} stage={stage or '-'}"}
    scene_key = _resolve_scene_key(repo_key, num)
    if scene_key is None:
        return {"hit": False, "reason": "", "detail": ""}
    segments = _query_segment_rows(
        repo_key, num, scene_key,
        default_scene=(scene_key in ("", "default")))
    last_coding = 0
    last_qa_pass = 0
    saw_qa = False
    for row in segments:
        if not row:
            continue
        agent = str(row[1] or "").strip().lower()
        seg_status = str(row[2] or "").strip()
        try:
            seq = int(row[0] or 0)
        except (TypeError, ValueError):
            seq = 0
        if agent == "coding" and seg_status == "completed":
            last_coding = max(last_coding, seq)
        elif agent == "qa":
            saw_qa = True
            if (seg_status == "completed"
                    and _qa_segment_verdict(row) in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX)):
                last_qa_pass = max(last_qa_pass, seq)
    if saw_qa and last_coding and last_coding > last_qa_pass:
        return {"hit": True, "reason": UNREVIEWED_HEAD_REASON,
                "detail": f"coding_seq={last_coding} last_qa_pass_seq={last_qa_pass}"}
    return {"hit": False, "reason": "", "detail": ""}


def resolve_pipeline_terminal_state(repo_key: str, issue_number, payload=None,
                                    labels=()) -> dict:
    """读取并判定目标 Issue 的终态（labels/payload 参与 external-block 判定）。"""
    inputs = load_issue_terminal_inputs(repo_key, issue_number)
    carried = payload.get("carried_context") if isinstance(payload, dict) else None
    block = detect_external_block(payload=payload, carried_context=carried, labels=labels)
    scene_key = _resolve_scene_key(repo_key, issue_number)
    if scene_key is None:
        segments: list = []
    else:
        segments = _query_segment_rows(
            repo_key, issue_number, scene_key,
            default_scene=(scene_key in ("", "default")))
    return evaluate_pipeline_terminal(
        status=inputs.get("status"), stage=inputs.get("stage"),
        segments=segments, external_block=block)


def load_issue_labels(repo_key: str, issue_number) -> list[str]:
    """best-effort 读取 Issue 标签（供巡检路径校验 external-block）。

    VCS 不可用/无 token/查询异常一律返回空列表（按未命中放行）。
    """
    num = normalize_issue_ident(issue_number)
    if not repo_key or not num:
        return []
    try:
        from src.api.a2a_terminal_guard import (
            fetch_issue_for_guard, normalize_labels, _FETCH_BUDGET_SECONDS)
        # Single timeout口径 (B2 remediation): share the terminal guard's
        # A2A_TERMINAL_GUARD_BUDGET (default 20s) instead of a second 10s scale.
        issue = fetch_issue_for_guard(
            repo_key, num, timeout=_FETCH_BUDGET_SECONDS)
        if not issue:
            return []
        return normalize_labels(issue.get("labels"))
    except Exception as exc:
        log.debug(f"[watchdog-redispatch] issue labels read failed "
                  f"repo={repo_key} issue=#{num}: {exc}")
        return []


def _query_recent_dispatch_payloads(repo_key: str, issue_number,
                                    target_agent: str,
                                    exclude_seq: int = 0) -> list[tuple]:
    if not repo_key or not is_native_issue_ident(issue_number):
        return []
    where = "repo_key=? AND issue_id=? AND event_type=? AND agent_type=?"
    params: list = [repo_key, _event_issue_ref(issue_number), "a2a_event",
                    str(target_agent or "").strip()]
    if int(exclude_seq or 0) > 0:
        # 排队事件在 drain 阶段复查守卫时排除自身，避免把本次派发计入上限而自锁。
        where += " AND seq<>?"
        params.append(int(exclude_seq))
    try:
        from src.domains.runtime import public as _runtime_public
        return _runtime_public.query_events_any(
            "seq, created_at, payload", where=where, params=tuple(params),
            order_by="seq DESC", limit=_REDISPATCH_PAYLOAD_QUERY_LIMIT)
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] dispatch payload query failed "
                    f"repo={repo_key} issue={issue_number}: {exc}")
        return []


def _payload_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def count_recent_redispatches(repo_key: str, issue_number, target_agent: str,
                              window_seconds: int | None = None,
                              exclude_seq: int = 0) -> int:
    """时间窗内同 Issue + 同目标 agent 的 watchdog 自动重派次数。

    ``exclude_seq`` 用于排队事件 drain 阶段复查时排除自身（否则本次事件已落库，
    带上重派标记会被计入上限而自我拦截）。
    """
    window = (DEFAULT_REDISPATCH_WINDOW_SECONDS if window_seconds is None
              else int(window_seconds))
    if window <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=window)
    count = 0
    for _seq, created_at, payload_raw in _query_recent_dispatch_payloads(
            repo_key, issue_number, target_agent, exclude_seq=exclude_seq):
        if not is_watchdog_redispatch_payload(_payload_dict(payload_raw)):
            continue
        dt = _parse_ts(created_at)
        if dt is None or dt < cutoff:
            continue
        count += 1
    return count


def redispatch_limit_state(repo_key: str, issue_number, target_agent: str,
                           limit: int | None = None,
                           window_seconds: int | None = None,
                           exclude_seq: int = 0) -> dict:
    """同 Issue 重派上限判定。超限返回 ``{"hit": True, ...}``，否则 ``{"hit": False}``。"""
    cap = DEFAULT_REDISPATCH_LIMIT if limit is None else int(limit)
    if cap <= 0:
        return {"hit": False, "count": 0, "limit": cap, "window": 0}
    window = (DEFAULT_REDISPATCH_WINDOW_SECONDS if window_seconds is None
              else int(window_seconds))
    count = count_recent_redispatches(
        repo_key, issue_number, target_agent, window, exclude_seq=exclude_seq)
    return {"hit": count >= cap, "count": count, "limit": cap, "window": window}


def resolve_original_context(repo_key: str, issue_number, target_agent: str,
                             payload=None) -> str:
    """回取重派原始 context：优先源事件 seq，其次同 Issue 同目标最近一条非空 context。"""
    seqs: list[int] = []
    if isinstance(payload, dict):
        for key in ("source_event_seq", "source_seq", "ref_seq", "redispatch_of",
                    "original_event_seq", "exclude_event_seq"):
            raw = payload.get(key)
            try:
                num = int(raw or 0)
            except (TypeError, ValueError):
                num = 0
            if num > 0 and num not in seqs:
                seqs.append(num)
    if seqs:
        try:
            from src.domains.runtime import public as _runtime_public
            for seq in seqs:
                ctx = str((_runtime_public.event_payload(seq) or {}).get("context") or "").strip()
                if ctx:
                    return ctx
        except Exception as exc:
            log.debug(f"[watchdog-redispatch] original context read failed: {exc}")
    for _seq, _created_at, payload_raw in _query_recent_dispatch_payloads(
            repo_key, issue_number, target_agent):
        ctx = str(_payload_dict(payload_raw).get("context") or "").strip()
        if ctx:
            return ctx
    return ""


def record_redispatch_skip(repo_key: str, issue_number, target_agent: str,
                           reason: str, detail: str = "") -> str:
    """结构化留痕（event_skipped + 日志），返回 detail 供调用方回显。

    ``issue_number`` 先归一为不带 ``#`` 的编号再交给 ``record_skip``——后者会
    自行补 ``#``，原样传 ``#4334`` 会落成 ``##4334``（QA 复审 Standards）。
    """
    num = normalize_issue_ident(issue_number)
    try:
        from src.api.a2a_dispatch_guard import record_skip
        record_skip(repo_key, num, target_agent, reason, detail=detail)
    except Exception as exc:
        log.warning(f"[watchdog-redispatch] record skip failed: {exc}")
    log.info(f"[watchdog-redispatch] skip repo={repo_key} issue=#{num} "
             f"target={target_agent} reason={reason} {detail}")
    return detail


def _classify_delivery(repo_key: str, issue_number, payload) -> dict:
    """best-effort 交付判定：合并 PR 且 merge commit 在基线祖先链。"""
    from src.domains.runtime.issue_closed_autoclose import (
        classify_issue_delivery,
        resolve_delivery_baseline_branch,
        DELIVERY_STATUS_UNKNOWN,
    )

    baseline = resolve_delivery_baseline_branch(
        repo_key, issue_number, payload=payload)
    if not baseline:
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "no_baseline"}
    try:
        return classify_issue_delivery(repo_key, issue_number, baseline)
    except Exception as exc:  # noqa: BLE001 - 查询失败不改既有重派行为
        log.debug(f"[watchdog-redispatch] delivery classify failed "
                  f"repo={repo_key} issue=#{issue_number}: {exc}")
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "classify_error"}


def guard_watchdog_redispatch(repo_key: str, issue_number, target_agent: str,
                              payload=None, labels=(), exclude_seq: int = 0) -> dict:
    """重派前综合守卫：终态预检 → 频次上限 → context 非空保护。

    返回 ``{}`` 表示放行；否则返回含 ``reason``/``detail``/``terminal`` 的判定
    结果，调用方据此短路本次派发。仅作用于 coding 目标、且仅为该派发声明为
    watchdog/自动重派的 payload（Spec 范围；普通 coding 派发不进入终态判定，
    避免误拦正常/人工派发——QA 复审 Spec）。
    """
    from src.domains.runtime.issue_closed_autoclose import DELIVERY_STATUS_DELIVERED

    if not repo_key or not issue_number:
        return {}
    if str(target_agent or "").strip().lower() != "coding":
        return {}
    payload = payload if isinstance(payload, dict) else {}
    if not is_watchdog_redispatch_payload(payload):
        return {}

    terminal = resolve_pipeline_terminal_state(repo_key, issue_number, payload, labels)
    if terminal.get("terminal"):
        detail = (f"target=coding criteria={terminal.get('criteria_source')} "
                  f"reason={terminal.get('reason')} "
                  f"marker={terminal.get('matched_marker') or ''}")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               PIPELINE_TERMINAL_REASON, detail)
        out = dict(terminal)
        out.update({"reason": PIPELINE_TERMINAL_REASON, "detail": detail})
        return out

    # 已合入且 merge commit 在基线祖先链 → 判已交付，不再补派唤醒。
    delivery = _classify_delivery(repo_key, issue_number, payload)
    if delivery.get("status") == DELIVERY_STATUS_DELIVERED:
        detail = (f"target=coding criteria=delivery.merged_in_baseline "
                  f"reason=delivered prs={len(delivery.get('prs') or [])}")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               DELIVERY_TERMINAL_REASON, detail)
        return {"terminal": True, "reason": DELIVERY_TERMINAL_REASON,
                "detail": detail, "criteria_source": "delivery.merged_in_baseline",
                "external_block": False, "qa_passed": False,
                "delivery_status": DELIVERY_STATUS_DELIVERED}

    if terminal.get("qa_infra_error"):
        # Issue #6133：QA infra 中断可重试，跳过 coding 整改式重派并留痕。
        detail = (f"target=coding criteria={terminal.get('criteria_source')} "
                  f"reason=qa_infra_error retry_agent=qa")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               QA_INFRA_ERROR_RETRY_REASON, detail)
        return {"terminal": False, "reason": QA_INFRA_ERROR_RETRY_REASON,
                "detail": detail,
                "criteria_source": terminal.get("criteria_source") or "",
                "external_block": False, "qa_passed": False,
                "qa_infra_error": True, "retry_agent": "qa"}

    if not str(payload.get("context") or "").strip():
        original = resolve_original_context(repo_key, issue_number, target_agent, payload)
        if original:
            payload["context"] = original
            log.info(f"[watchdog-redispatch] backfilled original context "
                     f"repo={repo_key} issue=#{issue_number} len={len(original)}")
        else:
            detail = "target=coding criteria=payload.context empty and no original context"
            record_redispatch_skip(repo_key, issue_number, target_agent,
                                   CONTEXT_EMPTY_REASON, detail)
            return {"terminal": False, "reason": CONTEXT_EMPTY_REASON,
                    "detail": detail, "criteria_source": "payload.context",
                    "external_block": False, "qa_passed": False}
    limit = redispatch_limit_state(
        repo_key, issue_number, target_agent, exclude_seq=exclude_seq)
    if limit.get("hit"):
        detail = (f"target=coding count={limit['count']} limit={limit['limit']} "
                  f"window={limit['window']}s")
        record_redispatch_skip(repo_key, issue_number, target_agent,
                               REDISPATCH_LIMIT_REASON, detail)
        return {"terminal": False, "reason": REDISPATCH_LIMIT_REASON,
                "detail": detail, "criteria_source": "redispatch.count",
                "external_block": False, "qa_passed": False,
                "count": limit["count"], "limit": limit["limit"]}
    return {}
