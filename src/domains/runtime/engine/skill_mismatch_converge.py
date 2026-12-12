from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.owner_db import db_pair

db, db_lock = db_pair("runtime")

#: 显式降级开关（默认关闭 = 保持 fail-closed 语义）。
DEGRADE_ENV = "GRAPE_SKILL_MISMATCH_DEGRADE"
#: 事件 payload 收敛留痕键（按 event seq 可反查评论/状态）。
CONVERGENCE_PAYLOAD_KEY = "_skill_mismatch_convergence"
SKILL_MISMATCH_MARK = "[skill_mismatch]"
#: 物料校验门禁拒绝标记。
SKILL_GATE_MARK = "技能物化校验未通过"

_TRUTHY = ("1", "true", "yes", "on", "y")


def degrade_enabled() -> bool:
    return str(os.environ.get(DEGRADE_ENV, "") or "").strip().lower() in _TRUTHY


def is_skill_mismatch_reason(reason: str, diag: dict | None = None) -> bool:
    if str((diag or {}).get("code") or "") in ("skill_mismatch", "skill_gate"):
        return True
    text = str(reason or "")
    return SKILL_MISMATCH_MARK in text or SKILL_GATE_MARK in text


def collect_missing_files(diag: dict | None, reason: str = "") -> list:
    diag = diag or {}
    out: list = []

    def _add(item):
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)

    for f in diag.get("missing_files") or []:
        _add(f)
    bound = str(diag.get("skill") or diag.get("bound") or "").strip()
    if bound:
        _add(f"{bound}/SKILL.md（绑定技能未物化）")
    actual = str(diag.get("actual") or "").strip()
    if actual and actual != bound:
        _add(f"实际将执行的技能: {actual}（与绑定 {bound or '-'} 不一致）")
    for f in diag.get("local_cache") or []:
        _add(f"本地/引擎缓存残留: {f}")
    if not out and reason:
        _add(f"详见失败原因：{str(reason)[:300]}")
    return out


def is_recoverable(diag: dict | None, reason: str = "") -> bool:
    diag = diag or {}
    explicit = diag.get("recoverable")
    if isinstance(explicit, bool):
        return explicit
    if collect_missing_files(diag, reason):
        return True
    if "not materialized" in str(reason or "").lower():
        return True
    return False


def build_convergence_status(diag: dict | None, reason: str = "") -> dict:
    _degrade = degrade_enabled()
    _recoverable = is_recoverable(diag, reason)
    _degrade_reason = ""
    if _degrade and not _recoverable:
        _recoverable = True
        _degrade_reason = (
            f"降级开关 {DEGRADE_ENV} 已开启：按可恢复处理（awaiting_input），"
            f"任务仍 fail-closed 失败，失败保持可观测")
    return {
        "recoverable": _recoverable,
        "degrade": _degrade,
        "degrade_reason": _degrade_reason,
        "status": "awaiting_input" if _recoverable else "failed",
    }


def retry_trail(seq: int) -> dict:
    """技能物化失败的重派轨迹（Issue #6695）。

    可重试派发错误会换引擎/worker 重派数轮，成败与耗尽都记在任务 errors 里。
    收敛文案必须带上这份证据，否则终态读起来只是「一次失败」，下游会把同一个
    注册源/取包问题重复派发一遍。
    """
    if not seq:
        return {}
    try:
        from src.kernel.session_manager import db as _sdb, db_lock as _sdl
        from src.domains.runtime.engine.transient_retry import (
            SKILL_MATERIALIZE, parse_task_errors, resolve_failure_retry_record)
    except Exception as _ie:
        log.warning(f"skill_mismatch converge: retry trail imports failed: {_ie}")
        return {}
    try:
        with _sdl:
            _row = _sdb.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE event_seq=? "
                "ORDER BY COALESCE(completed_at,'') DESC LIMIT 1",
                (int(seq),)).fetchone()
    except Exception as _pe_:
        log.warning(f"skill_mismatch converge: retry trail probe failed seq={seq}: {_pe_}")
        return {}
    trail = resolve_failure_retry_record(parse_task_errors(_row[0] if _row else None))
    if not trail or trail.get("error_class") != SKILL_MATERIALIZE:
        return {}
    trail["exhausted"] = trail.get("error_code") in ("TRANSIENT_RETRY_EXHAUSTED",
                                                     "DISPATCH_TRANSIENT_RETRY_EXHAUSTED")
    return trail


def build_comment(repo_key: str, issue_number, seq: int, reason: str,
                  diag: dict | None, status: dict, agent_type: str = "",
                  trail: dict | None = None) -> str:
    diag = diag or {}
    missing = collect_missing_files(diag, reason)
    _status = status.get("status") or "failed"
    _num = str(issue_number or "").lstrip("#")
    lines = [
        f"⚠️ 技能物化校验未通过，任务已被 fail-closed 拦截（Issue #{_num}）。",
        "",
        f"- 失败原因：{str(reason or '').strip()[:800] or '技能一致性校验未通过'}",
        f"- 失败节点：{agent_type or diag.get('agent_type') or '—'}",
        f"- 事件 seq：{seq}",
        f"- 当前状态：{_status}（{'可补齐后重跑' if _status == 'awaiting_input' else '不可恢复'}）",
    ]
    if missing:
        lines += ["", "### 缺失文件 / mismatch 项"]
        lines += [f"- {m}" for m in missing]
    if trail:
        lines += ["", "### 重派轨迹（技能物化重拉）",
                  f"- 已按可重试派发错误重派 {trail.get('attempts') or 0}/"
                  f"{trail.get('max') or 0} 次（换引擎 / 换 worker，每次重派重新下发"
                  f"取包通道并重新物化）"]
        if trail.get("exhausted"):
            lines += ["- 重派预算已耗尽：注册源与取包通道对本轮所有执行位置都未能落地"]
    if status.get("degrade_reason"):
        lines += ["", f"> {status['degrade_reason']}"]
    lines += [
        "",
        "### 修复指引",
        "1. 补齐缺失的技能 references / SKILL.md 后重新上传，或升级技能版本后重传；",
        "2. 清理工位或引擎原生目录下的残留技能缓存，避免按残留缓存跑错流程；",
        "3. 确认场景绑定的技能名与下发的技能一致（bound vs actual）；",
        f"4. 修复后重新派发该节点（event seq={seq} 可反查失败现场）。",
    ]
    return "\n".join(lines)


def build_notify_text(issue_number, reason: str, diag: dict | None,
                      status: dict) -> str:
    diag = diag or {}
    _num = str(issue_number or "").lstrip("#")
    missing = collect_missing_files(diag, reason)
    lines = [
        "技能物化校验失败，任务已被 fail-closed 拦截，请及时跟进。",
        "",
        f"Issue：#{_num}" if _num else "Issue：—",
        f"状态：{status.get('status') or 'failed'}",
        f"原因：{str(reason or '').strip()[:500] or '技能一致性校验未通过'}",
    ]
    if missing:
        lines.append("缺失/mismatch：" + "；".join(missing[:8]))
    if status.get("degrade_reason"):
        lines.append(f"降级：{status['degrade_reason']}")
    lines.append("修复：补齐 references/SKILL.md 后重传技能，清理残留技能缓存，再重新派发。")
    return "\n".join(lines)


def _default_post_comment(repo_key: str, issue_number, body: str) -> bool:
    from src.kernel.repo_key import from_repo_key, parse_repo_key
    from src.domains.mgmt.public import get_repo_token_with_refresh
    from src.domains.runtime.pipeline.event_pipeline import _post_issue_comment_ledgered
    _prov, _owner, _name = parse_repo_key(repo_key)
    _repository = from_repo_key(repo_key) or (_owner + "/" + _name if _owner and _name else "")
    return bool(_post_issue_comment_ledgered(
        _repository, issue_number, body,
        get_repo_token_with_refresh(repo_key) or "", repo_key=repo_key,
        origin_task="skill_mismatch_converge"))


def _default_set_status(repo_key: str, issue_number, target: str,
                        reason: str = "") -> bool:
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_number)
    if not num:
        return False
    if target == "awaiting_input":
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "UPDATE issue SET status='awaiting_input', completed_reason=?, "
                    "completed_at=NULL WHERE repo_key=? AND issue_number=? "
                    "AND status IN ('active','processing','failed')",
                    (f"skill_mismatch:{reason or 'recoverable'}"[:200], repo_key, num))
                changed = bool(getattr(c, "rowcount", 0) or 0)
                c.execute("SELECT owner_agent FROM issue WHERE repo_key=? AND issue_number=?",
                          (repo_key, num))
                _row = c.fetchone()
                db.commit()
            _owner = (_row[0] or "") if _row else ""
            try:
                from src.api.session_store import set_issue_stage
                set_issue_stage(repo_key, f"#{num}", "awaiting_input", _owner)
            except Exception as _se:
                log.warning(f"skill_mismatch converge: set stage failed "
                            f"{repo_key}/#{num}: {_se}")
            return changed
        except Exception as _e:
            log.warning(f"skill_mismatch converge: awaiting_input failed "
                        f"{repo_key}/#{num}: {_e}")
            return False
    try:
        from src.domains.runtime.issues_center import mark_issue_failed_if_no_active_nodes
        return bool(mark_issue_failed_if_no_active_nodes(repo_key, f"#{num}", 0))
    except Exception as _e:
        log.warning(f"skill_mismatch converge: failed status {repo_key}/#{num}: {_e}")
        return False


def _record_payload(seq: int, data: dict) -> None:
    if not seq:
        return
    import json
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
            if not row:
                return
            try:
                payload = json.loads(row[0] or "{}") if row[0] else {}
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                payload = {}
            _existing = payload.get(CONVERGENCE_PAYLOAD_KEY)
            if isinstance(_existing, dict):
                _existing.update(data)
                payload[CONVERGENCE_PAYLOAD_KEY] = _existing
            else:
                payload[CONVERGENCE_PAYLOAD_KEY] = data
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(payload, ensure_ascii=False), seq))
            db.commit()
    except Exception as _e:
        log.warning(f"skill_mismatch converge: payload write failed seq={seq}: {_e}")


def converge_skill_mismatch_failure(repo_key: str, issue_id, seq: int, reason: str,
                                    diag: dict | None = None, agent_type: str = "",
                                    *, poster=None, status_setter=None) -> dict:
    out = {"converged": False, "reason": "", "seq": int(seq or 0)}
    if not is_skill_mismatch_reason(reason, diag):
        out["reason"] = "not_skill_mismatch"
        return out
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_id)
    status = build_convergence_status(diag, reason)
    out.update({"issue": num, "status": status["status"],
                "recoverable": status["recoverable"],
                "degrade": status["degrade"],
                "missing_files": collect_missing_files(diag, reason)})
    if not repo_key or not num:
        out["reason"] = "missing_repo_or_issue"
        return out
    # 幂等：同 seq 只收敛一次（重复失败上报/多路径收口）
    try:
        import json
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (int(seq or 0),))
            _row = c.fetchone()
        if _row and _row[0]:
            try:
                _p = json.loads(_row[0]) or {}
            except Exception:
                _p = {}
            if isinstance(_p, dict) and isinstance(_p.get(CONVERGENCE_PAYLOAD_KEY), dict):
                out["reason"] = "already_converged"
                return out
    except Exception as _e:
        log.warning(f"skill_mismatch converge: idempotency probe failed seq={seq}: {_e}")
    comment_posted = False
    status_changed = False
    trail = retry_trail(seq)
    out["retry_trail"] = trail
    try:
        body = build_comment(repo_key, num, seq, reason, diag, status, agent_type, trail=trail)
        _poster = poster or _default_post_comment
        comment_posted = bool(_poster(repo_key, num, body))
    except Exception as _pe:
        log.warning(f"skill_mismatch converge: comment post failed "
                    f"{repo_key}/#{num} seq={seq}: {_pe}")
    try:
        _setter = status_setter or _default_set_status
        status_changed = bool(_setter(repo_key, num, status["status"],
                                      status.get("degrade_reason") or reason or ""))
    except Exception as _se:
        log.warning(f"skill_mismatch converge: status set failed "
                    f"{repo_key}/#{num} seq={seq}: {_se}")
    _record_payload(seq, {
        "seq": int(seq or 0),
        "issue_number": num,
        "status": status["status"],
        "recoverable": status["recoverable"],
        "degrade": status["degrade"],
        "degrade_reason": status["degrade_reason"],
        "missing_files": out["missing_files"],
        "retry_trail": trail,
        "comment_posted": comment_posted,
        "status_changed": status_changed,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    out.update({"converged": True, "reason": "ok",
                "comment_posted": comment_posted,
                "status_changed": status_changed})
    log.info(f"skill_mismatch converge: {repo_key}/#{num} seq={seq} "
             f"-> {status['status']} (comment={comment_posted}, status={status_changed}, "
             f"degrade={status['degrade']})")
    return out