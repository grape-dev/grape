
from __future__ import annotations

import asyncio

import json

import uuid as _uuid

from dataclasses import dataclass, field

from datetime import datetime, timedelta, timezone

from typing import Optional

from src.kernel.config import log
from src.kernel.issue_ident import (
    native_issue_number, is_native_issue_ident,
)

from src.api.watchdog_redispatch_guard import CONTEXT_EMPTY_REASON

from src.api.pipeline_constants import (
    PAUSED_ISSUE_STATUSES,
    TARGET_SOURCE_LEGACY_TEXT,
    TARGET_SOURCE_NOT_HANDOFF,
    TARGET_SOURCE_PIPELINE,
    TARGET_SOURCE_TERMINAL,
    TARGET_SOURCE_TEXT,
)

from src.domains.mgmt import public as mgmt_public
from src.domains.runtime import public as runtime_public

_CLAIMING_LEASE_MINUTES = 10

_RETRY_COOLDOWN_MINUTES = 30

_RACE_ALIGN_DELAY_SECONDS = 5

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

@dataclass
class CompensateContext:
    finding_id: str
    kind: str = ""
    task_id: str = ""
    repo_key: str = ""
    issue_id: str = ""
    status: str = ""
    completed_at: str = ""
    agent_type: str = ""
    target_agent: str = ""
    result_text: str = ""
    caller_user: Optional[dict] = None
    mode_payload: dict = field(default_factory=dict)
    verdict: str = ""
    action_meta: str = ""

def _load_finding(fid: str) -> Optional[CompensateContext]:
    row = mgmt_public.patrol_finding_row(fid)
    if not row:
        return None
    return CompensateContext(finding_id=row[0], kind=row[1] or "", task_id=row[2] or "",
                             repo_key=row[3] or "", issue_id=row[4] or "", status=row[5] or "")

def _set_finding(fid: str, status: str, meta: str) -> None:
    mgmt_public.patrol_finding_mark(fid, status, meta, _now_iso())

class Handler:
    name: str = "handler"

    def handle(self, ctx: CompensateContext) -> bool:
        raise NotImplementedError

class GateHandler(Handler):
    name = "gate"

    def handle(self, ctx: CompensateContext) -> bool:
        from src.api.patrol import compensate_enabled, compensate_repo_blocked
        if not compensate_enabled():
            ctx.verdict, ctx.action_meta = "disabled", "补偿开关被紧急关闭（meta）"
            return False
        if compensate_repo_blocked(ctx.repo_key):
            ctx.verdict, ctx.action_meta = "repo_blocklisted", "仓库在补偿黑名单"
            return False
        return True

class ClaimHandler(Handler):
    name = "claim"

    def handle(self, ctx: CompensateContext) -> bool:
        if not mgmt_public.patrol_finding_claim(ctx.finding_id, _now_iso()):
            ctx.verdict, ctx.action_meta = "not_open", f"状态={ctx.status}（已被消费/收敛）"
            return False
        ctx.status = "claiming"
        return True

class RecheckHandler(Handler):
    name = "recheck"

    def handle(self, ctx: CompensateContext) -> bool:
        from src.api import patrol as _p
        row = runtime_public.task_recheck_row(ctx.task_id)
        if not row:
            _set_finding(ctx.finding_id, "needs_human", "task_missing：原任务行不存在")
            ctx.verdict, ctx.action_meta = "task_missing", "原任务行不存在，转人工"
            return False
        ctx.completed_at, ctx.agent_type, result_text = row[0] or "", row[1] or "", row[2] or ""
        ctx.result_text = result_text
        ctx.target_agent, _target_source = _p.resolve_handoff_target(
            ctx.repo_key, ctx.issue_id or "", ctx.agent_type or "", result_text or "")
        if _target_source in (TARGET_SOURCE_NOT_HANDOFF, TARGET_SOURCE_TERMINAL):
            _set_finding(ctx.finding_id, "false_positive",
                         f"终检无交棒意图（source={_target_source}）")
            ctx.verdict, ctx.action_meta = "false_positive", f"终检无交棒意图（{_target_source}）"
            return False
        if _p.structured_handoff_exists(ctx.repo_key, ctx.issue_id or "",
                                        ctx.task_id or ""):
            _set_finding(ctx.finding_id, "false_positive", "终检结构化 handoff 已发生")
            ctx.verdict, ctx.action_meta = "false_positive", "终检结构化 handoff 已发生"
            return False
        _term = _p.issue_terminal(ctx.repo_key, ctx.issue_id or "")
        if _term:
            _set_finding(ctx.finding_id, "false_positive", f"issue 已终态（{_term}），用户已收敛，不补")
            ctx.verdict, ctx.action_meta = "false_positive", f"终检 issue 终态命中（{_term}）"
            return False
        if str(ctx.target_agent or "").strip().lower() == "coding":
            try:
                from src.api.watchdog_redispatch_guard import (
                    resolve_pipeline_terminal_state, record_redispatch_skip,
                    load_issue_labels, PIPELINE_TERMINAL_REASON,
                    QA_INFRA_ERROR_RETRY_REASON,
                )
                _labels = load_issue_labels(ctx.repo_key, ctx.issue_id or "")
                _pipeline_term = resolve_pipeline_terminal_state(
                    ctx.repo_key, ctx.issue_id or "",
                    {"target_agent": ctx.target_agent}, labels=_labels)
            except Exception as _pge:
                log.warning(f"[patrol-comp] pipeline terminal precheck failed: {_pge}")
                _pipeline_term = {}
            if _pipeline_term.get("terminal"):
                _detail = (f"target={ctx.target_agent} "
                           f"criteria={_pipeline_term.get('criteria_source')} "
                           f"reason={_pipeline_term.get('reason')} "
                           f"marker={_pipeline_term.get('matched_marker') or ''}")
                record_redispatch_skip(ctx.repo_key, ctx.issue_id or "",
                                       ctx.target_agent or "coding",
                                       PIPELINE_TERMINAL_REASON, _detail)
                _set_finding(ctx.finding_id, "false_positive",
                             f"pipeline 已终态（{_pipeline_term.get('reason')}"
                             f" @ {_pipeline_term.get('criteria_source')}），不补")
                ctx.verdict = "false_positive"
                ctx.action_meta = (f"终检 pipeline 终态命中"
                                   f"（{_pipeline_term.get('reason')}，"
                                   f"来源 {_pipeline_term.get('criteria_source')}）")
                return False
            if _pipeline_term.get("qa_infra_error"):
                _detail = (f"target={ctx.target_agent} "
                           f"criteria={_pipeline_term.get('criteria_source')} "
                           f"reason=qa_infra_error retry_agent=qa")
                record_redispatch_skip(ctx.repo_key, ctx.issue_id or "",
                                       ctx.target_agent or "coding",
                                       QA_INFRA_ERROR_RETRY_REASON, _detail)
                _set_finding(ctx.finding_id, "false_positive",
                             "QA 会话基础设施中断，应重试 QA 而非补派 coding")
                ctx.verdict = "false_positive"
                ctx.action_meta = (f"终检 QA infra 中断（来源 "
                                   f"{_pipeline_term.get('criteria_source')}），"
                                   f"跳过 coding 重派")
                return False
        if _p.l1_event_exists(ctx.repo_key, ctx.issue_id, ctx.completed_at, ctx.target_agent):
            _set_finding(ctx.finding_id, "false_positive", "终检 L1 命中（交棒已发生，入库慢）")
            ctx.verdict, ctx.action_meta = "false_positive", "终检 L1 命中"
            return False
        if _p.l2_downstream_exists(ctx.repo_key, ctx.issue_id, ctx.target_agent, ctx.completed_at,
                                   _p._subtask_parent(ctx.repo_key, ctx.issue_id or "")):
            _set_finding(ctx.finding_id, "false_positive", "终检 L2 命中（下游任务已出现）")
            ctx.verdict, ctx.action_meta = "false_positive", "终检 L2 命中"
            return False
        if _target_source not in (TARGET_SOURCE_TEXT, TARGET_SOURCE_LEGACY_TEXT):
            if _p.has_newer_issue_event(ctx.repo_key, ctx.issue_id or "", ctx.completed_at or ""):
                _set_finding(ctx.finding_id, "false_positive", "终检新段已出现（链已推进）")
                ctx.verdict, ctx.action_meta = "false_positive", "终检新段已出现"
                return False
        if not ctx.target_agent:
            _set_finding(ctx.finding_id, "needs_human", "target_unresolvable：下一棒意图不可解析，人工核对")
            ctx.verdict, ctx.action_meta = "target_unresolvable", "下一棒意图不可解析，转人工"
            return False
        if _target_source == TARGET_SOURCE_PIPELINE:
            _set_finding(ctx.finding_id, "needs_human",
                         f"pipeline_target_advisory：文本无交棒声明，按场景序推导建议"
                         f"下一棒={ctx.target_agent}，不自动派发，待人工确认")
            ctx.verdict = "pipeline_target_advisory"
            ctx.action_meta = f"场景推导建议 target={ctx.target_agent}，仅告警不派发"
            return False
        return True

class IdentityStrategy:
    def resolve(self, repo_key: str) -> Optional[dict]:
        raise NotImplementedError

class HostUserStrategy(IdentityStrategy):
    def resolve(self, repo_key: str):
        uid = mgmt_public.managed_repo_host_user(repo_key)
        if uid:
            return {"id": str(uid), "auth_type": "jwt", "username": f"host-user-{uid}"}
        return None

class ManagedUserFallbackStrategy(IdentityStrategy):
    def resolve(self, repo_key: str):
        uid = mgmt_public.repo_admin_user_id(repo_key)
        if uid:
            return {"id": str(uid), "auth_type": "jwt", "username": f"managed-user-{uid}"}
        return None

class IdentityHandler(Handler):
    name = "identity"
    strategies = None

    def handle(self, ctx: CompensateContext) -> bool:
        chain = self.strategies or [HostUserStrategy(), ManagedUserFallbackStrategy()]
        for s in chain:
            user = s.resolve(ctx.repo_key)
            if user:
                ctx.caller_user = user
                return True
        _set_finding(ctx.finding_id, "open", "auth_unavailable")
        ctx.verdict, ctx.action_meta = "auth_unavailable", "无托管主体，降级挂起"
        return False

class ModeStrategy:
    def recover(self, repo_key: str, issue_id: str) -> dict:
        raise NotImplementedError

class ModeUnrecoverable(Exception):
    pass

class PlainChainMode(ModeStrategy):
    def recover(self, repo_key: str, issue_id: str) -> dict:
        return {"is_subtask_mode": False, "parent_issue": ""}

class SubtaskChainMode(ModeStrategy):
    def recover(self, repo_key: str, issue_id: str) -> dict:
        from src.api.session_store import get_issue_stage, get_carried_context
        st = get_issue_stage(repo_key, issue_id) or {}
        if st.get("is_subtask_mode"):
            parent = (st.get("parent_issue_id") or "").strip()
            if not parent:
                raise ModeUnrecoverable("子任务模式但 parent_issue 缺失")
            return {"is_subtask_mode": True, "parent_issue": parent}
        return {"is_subtask_mode": False, "parent_issue": ""}

class ModeHandler(Handler):
    name = "mode"

    def handle(self, ctx: CompensateContext) -> bool:
        from src.api.session_store import get_carried_context
        try:
            st = SubtaskChainMode().recover(ctx.repo_key, ctx.issue_id)
        except ModeUnrecoverable as e:
            _set_finding(ctx.finding_id, "needs_human", f"mode_unrecoverable: {e}")
            ctx.verdict, ctx.action_meta = "mode_unrecoverable", str(e)
            return False
        ctx.mode_payload = dict(st)
        try:
            _raw_num = str(ctx.issue_id).lstrip("#")
            if not is_native_issue_ident(_raw_num):
                raise ValueError(f"invalid issue ident: {ctx.issue_id!r}")
            num = native_issue_number(_raw_num)
            ctx.mode_payload["carried_context"] = get_carried_context(ctx.repo_key, num)
        except (ValueError, TypeError):
            ctx.mode_payload["carried_context"] = {}
        return True

_REDISPATCH_CONTEXT_DB_CAP = 500


def _compensate_context(marker: str, task_id: str, agent_type: str,
                         concl: str, finding_id: str = "") -> str:
    prefix = (f"巡检器补偿交棒[compensated_by={marker}]：原任务 {task_id}"
              f"（{agent_type or 'agent'}）已完成但未交下游，按其自报 next_step 补发。")
    concl_part = (f" 原任务结论：{concl}" if concl else
                  " 原任务无可读结论（result_text 空），仅按自报 next_step 补发。")
    tail = f" finding={finding_id}" if finding_id else ""
    total = len(prefix) + len(concl_part) + len(tail)
    if total > _REDISPATCH_CONTEXT_DB_CAP:
        room = _REDISPATCH_CONTEXT_DB_CAP - len(prefix) - len(tail)
        concl_part = (f" 原任务结论：{concl[:max(0, room - len(' 原任务结论：'))]}…(截断)"
                      if concl and room > len(" 原任务结论：") else
                      " 原任务无可读结论（结论超长被截），仅按自报 next_step 补发。")
        total = len(prefix) + len(concl_part) + len(tail)
        if total > _REDISPATCH_CONTEXT_DB_CAP:
            keep = _REDISPATCH_CONTEXT_DB_CAP - len(prefix) - len(tail)
            concl_part = concl_part[:max(0, keep)] if keep > 0 else ""
    return prefix + concl_part + tail


def _conclusion_snippet(result_text: str) -> str:
    try:
        data = json.loads(result_text or "")
        if isinstance(data, dict):
            c = data.get("conclusion")
            if isinstance(c, str) and c.strip():
                return c.strip()
    except Exception:
        pass
    return (result_text or "").strip()

def _align_convergence_once(repo_key: str, issue_id: str) -> int:
    num = str(issue_id or "").lstrip("#")
    if not repo_key or not num or num.startswith("pr_"):
        return 0
    try:
        from src.domains.runtime.routes.issues import _sync_issue_pipeline_terminal
        return _sync_issue_pipeline_terminal(repo_key, _native_issue_number(num)) or 0
    except Exception as e:
        log.warning(f"[patrol-comp] align convergence failed (repo={repo_key} issue={issue_id}): {e}")
        return -1

async def _align_convergence_delayed(repo_key: str, issue_id: str,
                                      delay: int = _RACE_ALIGN_DELAY_SECONDS) -> int:
    await asyncio.sleep(delay)
    return _align_convergence_once(repo_key, issue_id)

def _post_dispatch_race_check(ctx: "CompensateContext") -> str:
    from src.api import patrol as _p
    try:
        term = _p.issue_terminal(ctx.repo_key, ctx.issue_id or "")
    except Exception as e:
        log.warning(f"[patrol-comp] post-dispatch terminal check failed: {e}")
        return ""
    if not term or term in PAUSED_ISSUE_STATUSES:
        return ""
    aligned = _align_convergence_once(ctx.repo_key, ctx.issue_id or "")
    try:
        asyncio.get_running_loop().create_task(
            _align_convergence_delayed(ctx.repo_key, ctx.issue_id or ""))
    except RuntimeError:
        pass
    return f"race_detected:{term}→aligned:{aligned}+delayed-resweep"

class DispatchHandler(Handler):
    name = "dispatch"

    async def handle(self, ctx: CompensateContext) -> bool:
        from src.domains.runtime.routes.webhook import A2AHandoffBody, a2a_endpoint
        from src.api import patrol as _p
        marker = f"patrol:{ctx.task_id}:{_now_iso()}"
        repository = ctx.repo_key.split(":", 1)[1] if ":" in ctx.repo_key else ctx.repo_key
        _idem_key = _p.handoff_idempotency_key(ctx.task_id, ctx.target_agent or "")
        _concl = _conclusion_snippet(ctx.result_text)
        _ctx_text = _compensate_context(
            marker, ctx.task_id, ctx.agent_type or "", _concl,
            finding_id=ctx.finding_id or "")
        payload = {
            "repository": repository,
            "account": repository.split("/", 1)[0],
            "issue_number": str(ctx.issue_id).lstrip("#"),
            "pr_number": "",
            "context": _ctx_text,
            "compensated_by": marker,
            "idempotency_key": _idem_key,
            "redispatch_mode": "watchdog",
            "redispatch_of": ctx.task_id,
        }
        payload.update(ctx.mode_payload)
        if not str(payload.get("context") or "").strip():
            _fallback_ctx = _conclusion_snippet(ctx.result_text)
            if _fallback_ctx:
                payload["context"] = _compensate_context(
                    marker, ctx.task_id, ctx.agent_type or "", _fallback_ctx)
            else:
                _set_finding(ctx.finding_id, "needs_human",
                             f"{CONTEXT_EMPTY_REASON}：重派 context 为空且无可回填结论")
                ctx.verdict, ctx.action_meta = CONTEXT_EMPTY_REASON, "空 context 禁止重派"
                return False
        try:
            res = await a2a_endpoint(
                None, A2AHandoffBody(agent=ctx.target_agent, payload=payload,
                                     idempotency_key=_idem_key),
                ctx.caller_user)
        except Exception as e:
            _set_finding(ctx.finding_id, "open", f"dispatch_error: {e}")
            ctx.verdict, ctx.action_meta = "dispatch_error", str(e)
            return False
        _skip = self._terminal_skip_reason(res)
        if _skip:
            _set_finding(ctx.finding_id, "false_positive",
                         f"terminal guard skip: {_skip}")
            ctx.verdict, ctx.action_meta = "terminal_skip", f"guard skip: {_skip}"
            return False
        ok, summary = self._summarize(res)
        if ok:
            _hit = "idempotent_hit" if (isinstance(res, dict) and res.get("idempotent")) or \
                   "duplicate idempotency_key" in summary else ""
            _race = _post_dispatch_race_check(ctx)
            _meta = (f"idempotent_hit | {marker} → {summary}" if _hit else f"{marker} → {summary}")
            if _race:
                _meta = f"{_race} | {_meta}"
            _set_finding(ctx.finding_id, "compensated", _meta)
            ctx.verdict, ctx.action_meta = "compensated", (f"{_race} | " if _race else "") + summary
            return True
        if isinstance(res, dict) and "duplicate_handoff" in str(res.get("error") or "") + summary:
            _set_finding(ctx.finding_id, "false_positive", "派发撞端点 duplicate_handoff：交棒已发生（终检后到达）")
            ctx.verdict, ctx.action_meta = "false_positive", "端点 duplicate_handoff（交棒已发生）"
            return False
        if self._is_permanent_failure(res):
            _set_finding(ctx.finding_id, "permanent_failure", f"dispatch_permanent: {summary}")
            ctx.verdict, ctx.action_meta = "dispatch_permanent_failure", summary
            return False
        _set_finding(ctx.finding_id, "open", f"dispatch_failed: {summary}")
        ctx.verdict, ctx.action_meta = "dispatch_failed", summary
        return False

    @staticmethod
    def _terminal_skip_reason(res) -> str:
        payload: dict = {}
        if isinstance(res, dict):
            payload = res
        else:
            try:
                body = getattr(res, "body", b"") or b""
                if isinstance(body, memoryview):
                    body = body.tobytes()
                import json as _json_local
                payload = _json_local.loads(body.decode("utf-8", "replace")) if body else {}
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            return ""
        val = payload.get("skipped")
        return str(val) if val else ""

    @staticmethod
    def _is_permanent_failure(res) -> bool:
        if isinstance(res, dict):
            if res.get("skipped"):
                return True
            return res.get("status") not in ("ok", None)
        code = getattr(res, "status_code", 0)
        return 400 <= code < 500

    @staticmethod
    def _summarize(res) -> tuple[bool, str]:
        if isinstance(res, dict):
            status = res.get("status")
            return status == "ok", json.dumps(res, ensure_ascii=False)[:300]
        code = getattr(res, "status_code", 0)
        try:
            body = getattr(res, "body", b"") or b""
            if isinstance(body, memoryview):
                body = body.tobytes()
            summary = body.decode("utf-8", "replace")[:300]
        except Exception:
            summary = "<opaque response>"
        return code == 200, f"HTTP {code} {summary}"

def build_chain() -> list[Handler]:
    return [GateHandler(), ClaimHandler(), RecheckHandler(), IdentityHandler(), ModeHandler()]

async def compensate_finding(finding_id: str) -> str:
    def _sync_chain():
        ctx = _load_finding(finding_id)
        if ctx is None:
            return None, False
        for handler in build_chain():
            if not handler.handle(ctx):
                log.info(f"[patrol-comp] {handler.name} short-circuit "
                         f"finding={finding_id} → {ctx.verdict}")
                return ctx, False
        return ctx, True
    ctx, dispatch = await asyncio.to_thread(_sync_chain)
    if ctx is None:
        return "missing"
    if not dispatch:
        return ctx.verdict
    dispatcher = DispatchHandler()
    ok = await dispatcher.handle(ctx)
    log.info(f"[patrol-comp] dispatch finding={finding_id} verdict={ctx.verdict} ok={ok}")
    return ctx.verdict

def reclaim_stale_claimings() -> int:
    _lease = datetime.now(timezone.utc) - timedelta(minutes=_CLAIMING_LEASE_MINUTES)
    recycled = mgmt_public.patrol_reclaim_stale_claimings(_lease.isoformat())
    if recycled:
        log.info(f"[patrol] claiming 孤儿回收 {recycled} 条（租约 {_CLAIMING_LEASE_MINUTES}min）")
    return recycled

async def compensate_open_findings(limit: int = 20) -> dict:
    cooldown = datetime.now(timezone.utc) - timedelta(minutes=_RETRY_COOLDOWN_MINUTES)
    ids = mgmt_public.patrol_open_finding_ids(cooldown.isoformat(), limit)
    counts: dict[str, int] = {}
    for fid in ids:
        verdict = await compensate_finding(fid)
        counts[verdict] = counts.get(verdict, 0) + 1
    return counts

from src.domains.runtime.vcs.api_client import _native_issue_number
