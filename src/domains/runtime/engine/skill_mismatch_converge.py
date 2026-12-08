"""Issue #5206：skill_mismatch fail-closed 失败收敛出口。

守卫（``[skill_mismatch]``、技能物化校验）拦截任务后，仅把事件/任务置 failed
不足以让失败对外可见：Issue 长期停在 processing（仅 stalled=true）、负责人只能
人工轮询 redispatch 才发现。本模块在守卫杀任务的收口处提供统一「失败收敛」：
评论（含缺失文件清单 / mismatch 项）、Issue 状态收敛（awaiting_input / failed）、
事件 payload 留痕（按 event seq 可追溯），并提供默认关闭的显式降级开关。

设计约束（Spec v2）：
- 不改变守卫 fail-closed 的判定逻辑本身，只补失败后的表达与收敛；
- 降级开关 ``GRAPE_SKILL_MISMATCH_DEGRADE`` 默认关闭；开启时按可恢复处理
  （awaiting_input）并记录降级原因，失败仍可观测（评论/事件照常写入）；
- 收敛路径自身异常只记日志，绝不上抛，避免二次静默。
"""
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
#: 技能一致性拒绝的统一标记（``skill_materialize.skill_mismatch_error`` 产出）。
SKILL_MISMATCH_MARK = "[skill_mismatch]"
#: 物料校验门禁拒绝标记。
SKILL_GATE_MARK = "技能物化校验未通过"

_TRUTHY = ("1", "true", "yes", "on", "y")


def degrade_enabled() -> bool:
    """显式降级开关是否开启（默认关闭，每次调用读 env，运行期可调）。"""
    return str(os.environ.get(DEGRADE_ENV, "") or "").strip().lower() in _TRUTHY


def is_skill_mismatch_reason(reason: str, diag: dict | None = None) -> bool:
    """失败原因/诊断是否属于 skill_mismatch（守卫拦截）族。"""
    if str((diag or {}).get("code") or "") in ("skill_mismatch", "skill_gate"):
        return True
    text = str(reason or "")
    return SKILL_MISMATCH_MARK in text or SKILL_GATE_MARK in text


def collect_missing_files(diag: dict | None, reason: str = "") -> list:
    """缺失文件清单（供失败评论/通知，去重保序）。

    来源优先级：diag 显式 ``missing_files`` → 绑定技能 ``SKILL.md``（未物化）→
    本地/引擎缓存残留（actual 可能是将跑错的技能）。
    """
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
    """失败是否可补齐后重跑（awaiting_input）而非不可恢复（failed）。

    判定口径：
    - diag 显式 ``recoverable`` 布尔优先；
    - 缺失文件 / 本地缓存残留 / 绑定技能未物化 → 可补齐重跑；
    - 降级开关开启 → 一律按可恢复处理（调用方另记降级原因）。
    """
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
    """计算收敛结论：{recoverable, degrade, degrade_reason, status}。"""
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


def build_comment(repo_key: str, issue_number, seq: int, reason: str,
                  diag: dict | None, status: dict, agent_type: str = "") -> str:
    """构造失败评论正文（含缺失文件清单 / mismatch 项 / event seq / 修复指引）。"""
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
    """负责人/管理员通知正文（原因 + 缺失文件 + 可执行修复指引）。"""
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
    """默认评论投递（复用平台卡驱动 + 评论台账，bot 身份回帖）。"""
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
    """默认状态收敛：可恢复 → awaiting_input（含 stage），否则 → failed。

    awaiting_input 允许从 failed 回收（守卫已先写 failed 终态，这里是失败收敛的
    覆盖，属同一次失败处置，不改变 fail-closed 的任务失败语义）。
    """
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
    """把收敛结论写入 events.payload（幂等：已有则合并，保留首次失败现场）。"""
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
    """skill_mismatch 失败收敛统一出口（评论 + 状态 + 留痕）。

    幂等：同一 ``seq`` 已收敛（events.payload 已有键）→ 直接返回 ``already``。
    任何异常只记日志并保留可观测结论，绝不上抛阻断任务失败链路。
    poster / status_setter 可注入（测试用）。
    """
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
    try:
        body = build_comment(repo_key, num, seq, reason, diag, status, agent_type)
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