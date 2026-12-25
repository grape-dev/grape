from __future__ import annotations

import json
from datetime import datetime, timezone

from src.kernel.config import log

# 事件 payload 观测键（幂等覆盖，供事件详情/排查读取）。
OBS_KEY_ANCHOR_ENQUEUE = "_anchor_enqueue"
OBS_KEY_ANCHOR_DRIFT = "_anchor_drift"
OBS_KEY_ANCHOR_REDISPATCH = "_anchor_redispatch"

_SHORT_LEN = 12


def same_commit(left: str, right: str) -> bool:
    a = (left or "").strip().lower()
    b = (right or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) <= len(b):
        return b.startswith(a)
    return a.startswith(b)


# 交付 head 对账结论（Issue #7496）：实时分支 tip 是权威基准，pulls get head.sha 只是
# 辅助证据。两源一致、或辅助源滞后而权威 tip 已与实际检出 head 一致时通过；受控复核
# 后仍无法与任一侧对齐才判真实分叉拦截。
HEAD_RECONCILE_CONSISTENT = "consistent"
HEAD_RECONCILE_TIP_ONLY = "tip_only"
HEAD_RECONCILE_PULLS_LAG = "pulls_lag"
HEAD_RECONCILE_DIVERGED = "diverged"
HEAD_RECONCILE_TIP_UNRESOLVED = "tip_unresolved"

# 通过类结论：权威 tip 与辅助证据一致，或辅助源滞后且实际 head 已在权威 tip 上。
HEAD_RECONCILE_PASS_STATUSES = frozenset((
    HEAD_RECONCILE_CONSISTENT, HEAD_RECONCILE_TIP_ONLY, HEAD_RECONCILE_PULLS_LAG))


def reconcile_head_sources(branch_tip_sha: str, pulls_head_sha: str, *,
                           current_sha: str = "", tip_source: str = "",
                           pulls_source: str = "pulls.get:head.sha",
                           read_at: str = "", recheck=None) -> dict:
    """按「实时分支 tip 权威 + pulls head.sha 辅助」对账交付 head（Issue #7496）。

    权威值 = ``branch_tip_sha``（实时 branches tip）；``pulls_head_sha`` 只作交叉
    校验证据，不单独判定不一致。两源不一致时先调用一次 ``recheck`` 做受控复核
    （重新读取实时 tip 与 pulls head）；复核后仍不一致时：实际检出 head
    （``current_sha``）已在权威 tip 上 → 判 ``pulls_lag``（辅助快照滞后，通过）；
    否则判 ``diverged``（真实分叉，由调用方拦截）。实时 tip 取不到 → 显式
    ``tip_unresolved``，不静默当作一致。

    返回 ``{status, pass, authoritative_sha, evidence, reason, rechecked}``；
    ``evidence`` 含两 sha、各自来源与读取时点，供审计/评论链输出。
    """
    tip = (branch_tip_sha or "").strip()
    pulls = (pulls_head_sha or "").strip()
    current = (current_sha or "").strip()
    stamp = str(read_at or "").strip() or datetime.now(timezone.utc).isoformat()
    evidence = {
        "branch_tip_sha": tip,
        "branch_tip_source": str(tip_source or ""),
        "pulls_head_sha": pulls,
        "pulls_head_source": str(pulls_source or ""),
        "current_sha": current,
        "read_at": stamp,
    }
    rechecked = False

    def _status(name: str, reason: str = "") -> dict:
        return {"status": name, "pass": name in HEAD_RECONCILE_PASS_STATUSES,
                "authoritative_sha": evidence["branch_tip_sha"] or current or pulls,
                "evidence": evidence, "reason": reason, "rechecked": rechecked}

    if not tip:
        return _status(HEAD_RECONCILE_TIP_UNRESOLVED, "branch_tip_unresolved")

    def _read_sources():
        nonlocal tip, pulls, rechecked
        if not callable(recheck):
            return
        rechecked = True
        got = recheck() or {}
        new_tip = str(got.get("branch_tip_sha") or "").strip()
        new_pulls = str(got.get("pulls_head_sha") or "").strip()
        if new_tip:
            tip = new_tip
            evidence["branch_tip_sha"] = tip
        if new_pulls:
            pulls = new_pulls
            evidence["pulls_head_sha"] = pulls
        evidence["rechecked_at"] = datetime.now(timezone.utc).isoformat()

    if not pulls:
        # 辅助源缺失/为空：权威 tip 仍可判定通过，但显式留痕「辅助证据缺失」。
        return _status(HEAD_RECONCILE_TIP_ONLY, "pulls_head_missing")
    if same_commit(tip, pulls):
        return _status(HEAD_RECONCILE_CONSISTENT)
    # 两源不一致：一次受控复核，确认是瞬时快照滞后还是真实分叉。
    _read_sources()
    if same_commit(tip, pulls):
        return _status(HEAD_RECONCILE_CONSISTENT, "recheck_reconciled")
    if current and same_commit(tip, current):
        # 实际检出/锚点 head 已在权威 tip 上，pulls head.sha 仅是滞后快照 → 通过。
        return _status(HEAD_RECONCILE_PULLS_LAG, "pulls_snapshot_lag")
    if current and same_commit(pulls, current):
        # 实际 head 与辅助源一致，但权威 tip 不一致（受控复核后仍分叉）→ 真实分叉。
        return _status(HEAD_RECONCILE_DIVERGED, "head_sources_diverged")
    if not current:
        # 无实际 head 可对齐依据：以权威 tip 为交付 head，标注辅助差异供审计。
        return _status(HEAD_RECONCILE_TIP_ONLY, "pulls_head_differs_authority")
    return _status(HEAD_RECONCILE_DIVERGED, "head_sources_diverged")


def evaluate_anchor(injected_sha: str, live_sha: str, live_reason: str = "") -> dict:
    injected = (injected_sha or "").strip().lower()
    live = (live_sha or "").strip().lower()
    reason = str(live_reason or "")
    drift = bool(injected and live and not same_commit(injected, live))
    return {
        "injected_sha": injected,
        "live_sha": live,
        "drift": drift,
        "live_resolved": bool(live),
        "live_query_failed": bool(not live and reason.startswith("pr_query_failed")),
        "reason": reason,
    }


def enqueue_observation(delivery_info: dict, *, repo_key: str = "", pr_number="",
                        issue_number="", agent: str = "qa") -> dict:
    info = delivery_info or {}
    return {
        "event": "anchor_enqueue",
        "phase": "enqueue",
        "repo_key": repo_key or "",
        "pr_number": str(pr_number or ""),
        "issue_number": str(issue_number or ""),
        "agent": agent or "",
        "delivery_sha": str(info.get("delivery_sha") or ""),
        "delivery_ref": str(info.get("delivery_ref") or ""),
        "context_sha": str(info.get("context_sha") or ""),
        "source": str(info.get("delivery_sha_source") or ""),
    }


def drift_observation(anchor: dict, *, repo_key: str = "", pr_number="",
                      issue_number="", agent: str = "qa", phase: str = "workspace",
                      redispatch_count: int = 0) -> dict:
    a = anchor or {}
    return {
        "event": "anchor_drift",
        "phase": phase,
        "repo_key": repo_key or "",
        "pr_number": str(pr_number or ""),
        "issue_number": str(issue_number or ""),
        "agent": agent or "",
        "expected_sha": str(a.get("injected_sha") or ""),
        "actual_sha": str(a.get("live_sha") or ""),
        "drift": bool(a.get("drift")),
        "live_resolved": bool(a.get("live_resolved")),
        "live_query_failed": bool(a.get("live_query_failed")),
        "reason": str(a.get("reason") or ""),
        "redispatch_count": int(redispatch_count or 0),
    }


def redispatch_observation(anchor: dict, *, repo_key: str = "", pr_number="",
                           issue_number="", agent: str = "qa",
                           attempt: int = 0, reason: str = "") -> dict:
    a = anchor or {}
    short = (lambda s: (s or "")[:_SHORT_LEN] or "-")
    return {
        "event": "anchor_realign_retry",
        "phase": "workspace",
        "repo_key": repo_key or "",
        "pr_number": str(pr_number or ""),
        "issue_number": str(issue_number or ""),
        "agent": agent or "",
        "attempt": int(attempt or 0),
        "expected_sha": str(a.get("injected_sha") or ""),
        "actual_sha": str(a.get("live_sha") or ""),
        "reason": str(reason or a.get("reason") or ""),
        "summary": f"head drift detected; in-process re-align retry #{attempt} "
                   f"(re-fetch pulls head, not a new A2A dispatch; "
                   f"expected={short(a.get('injected_sha'))} "
                   f"actual={short(a.get('live_sha'))})",
    }


def sync_env_anchor(env_extra: dict, delivery_info: dict) -> dict:
    if not isinstance(env_extra, dict) or not isinstance(delivery_info, dict):
        return {}
    if not delivery_info.get("aligned"):
        return {}
    live = (delivery_info.get("sha") or delivery_info.get("new_sha") or "").strip()
    if not live:
        return {}
    prev = (env_extra.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
    # Issue #6513：只有执行时 pulls.get 真正解析成功（``live_verified``）才把该 head
    # 标为权威来源并刷新取值时点。pulls get 失败但沿用注入锚点时该标记为 False，
    # 此时必须保留旧值/旧来源/旧时点，不得把未核验锚点伪标成执行时权威；非 PR
    # inspector 的 sha 来自 origin/<branch>，按 ``sha_source`` 如实标注。
    verified = delivery_info.get("live_verified", True)
    sha_source = (delivery_info.get("sha_source") or "").strip()
    if not verified and not sha_source:
        return {}
    try:
        from src.domains.runtime.engine.a2a_sha_authority import DELIVERY_SHA_SOURCE_API
    except Exception:  # noqa: BLE001 - 常量不可用时保持同值，不阻断 env 同步
        DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
    unchanged = bool(prev and same_commit(prev, live))
    env_extra["GRAPE_REVIEW_HEAD_SHA"] = live
    if verified:
        if (not unchanged
                or env_extra.get("GRAPE_REVIEW_HEAD_SHA_SOURCE") != DELIVERY_SHA_SOURCE_API):
            env_extra["GRAPE_REVIEW_HEAD_SHA_SOURCE"] = DELIVERY_SHA_SOURCE_API
        if not unchanged or not env_extra.get("GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"):
            env_extra["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"] = datetime.now(timezone.utc).isoformat()
    else:
        env_extra["GRAPE_REVIEW_HEAD_SHA_SOURCE"] = sha_source
    ref = (delivery_info.get("ref") or "").strip()
    if ref:
        env_extra["GRAPE_REVIEW_HEAD_REF"] = ref
    if unchanged:
        return {}
    return {"previous": prev, "live": live}


def sync_env_anchor_logged(env_extra: dict, delivery_info: dict, *,
                           log_prefix: str = "") -> dict:
    try:
        changed = sync_env_anchor(env_extra, delivery_info)
        if changed:
            log.info(f"{log_prefix}review anchor env synced to live head "
                     f"prev={(changed.get('previous') or '-')[:12]} "
                     f"live={(changed.get('live') or '-')[:12]}")
        return changed
    except Exception as e:  # noqa: BLE001 - env 同步失败不阻断执行
        log.warning(f"{log_prefix}review anchor env sync failed: {e}")
        return {}


def record_anchor_observation(seq, key: str, obs: dict) -> None:
    if not seq or not key or not isinstance(obs, dict):
        return
    try:
        from src.domains.runtime.event_store import merge_event_payload
        merge_event_payload(int(seq), {key: obs})
    except Exception as e:  # noqa: BLE001 - 观测落库失败不阻断派发
        log.warning(f"review anchor: merge event payload failed seq={seq} key={key}: {e}")
    try:
        log.info(f"review anchor: {key} {json.dumps(obs, ensure_ascii=False)}")
    except Exception:  # noqa: BLE001
        log.info(f"review anchor: {key} seq={seq}")


def compose_fallback_comment(expected_sha: str, actual_sha: str, *,
                             pr_number="", reason: str = "",
                             evidence: dict | None = None) -> str:
    exp = (expected_sha or "").strip() or "-"
    act = (actual_sha or "").strip() or "-"
    _reason = (reason or "delivery_head_unrefreshable").strip()
    _ev = evidence if isinstance(evidence, dict) else {}
    _diverged = (HEAD_RECONCILE_DIVERGED in _reason
                 or "diverged" in _reason)
    _tip = str(_ev.get("branch_tip_sha") or "").strip()
    _pulls = str(_ev.get("pulls_head_sha") or "").strip()
    _tip_src = str(_ev.get("branch_tip_source") or "").strip()
    _pulls_src = str(_ev.get("pulls_head_source") or "").strip()
    _read_at = str(_ev.get("read_at") or "").strip()
    if _diverged:
        lead = ("锚点真实分叉：实时分支 tip 与 `pulls get` head.sha 经受控复核后仍不一致，"
                "且实际检出 head 不在权威 tip 上，本轮未产出审查结论（finding）。")
        tail = ("说明：这是真实分叉（非瞬时快照滞后），请先核对 PR head 与分支 tip 的对应"
                "关系并重新推送/发起审查后再试。")
    elif _reason.startswith(HEAD_RECONCILE_TIP_UNRESOLVED):
        lead = ("锚点一致性校验未完成：未能读取实时分支 tip，本轮未产出审查结论（finding），"
                "以免在未核验的旧树上产出伪结论。")
        tail = "说明：请稍后重试；仍无法读取实时分支 tip 时请人工核对 PR head。"
    else:
        lead = "锚点一致性校验未通过，本轮未产出审查结论（finding），以免在旧树上产出伪结论。"
        tail = ("说明：工作区未能对齐到权威交付 head（可能 PR head 在派发后持续前移或"
                "对齐失败）。请确认 PR head 是否仍在变化后重试。")
    lines = [lead, "", f"- 权威分支 tip sha：`{_tip or exp}`"
                        + (f"（来源：{_tip_src}）" if _tip_src else ""),
             f"- `pulls get` head.sha：`{_pulls or act}`"
                        + (f"（来源：{_pulls_src}）" if _pulls_src else "")]
    if _read_at:
        lines.append(f"- 对账时点：{_read_at}")
    lines.append(f"- 失败原因：{_reason}")
    lines += ["", tail]
    return "\n".join(lines)


def _resolve_bot_token(repo_key: str, token: str) -> str:
    tok = (token or "").strip()
    if tok:
        return tok
    try:
        from src.kernel.token_service import get_bot_identity_token
        return (get_bot_identity_token(repo_key) or "").strip()
    except Exception as e:  # noqa: BLE001 - 解析失败按无 token 处理
        log.warning(f"review anchor: resolve bot identity token failed repo={repo_key}: {e}")
        return ""


def post_fallback_pr_comment(repo_key: str, repository: str, pr_number,
                             expected_sha: str, actual_sha: str, *,
                             reason: str = "", token: str = "",
                             agent_type: str = "qa",
                             evidence: dict | None = None) -> bool:
    if not repo_key or not pr_number:
        return False
    bot_token = _resolve_bot_token(repo_key, token)
    if not bot_token:
        log.warning(f"review anchor: fallback comment skipped (no bot token) "
                    f"repo={repo_key} pr=#{pr_number}")
        return False
    body = compose_fallback_comment(expected_sha, actual_sha,
                                    pr_number=pr_number, reason=reason,
                                    evidence=evidence)
    try:
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_pr
        _post_result_to_pr(repository or repo_key.split(":", 1)[-1], str(pr_number),
                           body, bot_token, agent_type or "qa", repo_key=repo_key)
        log.info(f"review anchor: fallback comment posted repo={repo_key} "
                 f"pr=#{pr_number} expected={(expected_sha or '-')[:12]} "
                 f"actual={(actual_sha or '-')[:12]} reason={reason or '-'}")
        return True
    except Exception as e:  # noqa: BLE001 - 回帖失败不阻断失败收口
        log.warning(f"review anchor: fallback comment failed repo={repo_key} "
                    f"pr=#{pr_number}: {e}")
        return False


def post_fallback_for_exception(err, repo_key: str, *, repository: str = "",
                                pr_number="", token: str = "",
                                agent_type: str = "qa",
                                log_prefix: str = "") -> bool:
    anchor = dict(getattr(err, "anchor", {}) or {})
    if not anchor.get("anchor_fallback"):
        return False
    try:
        return post_fallback_pr_comment(
            repo_key, repository or (repo_key.split(":", 1)[-1] if repo_key else ""),
            pr_number,
            anchor.get("anchor_expected_sha", ""),
            anchor.get("anchor_actual_sha", ""),
            reason=getattr(err, "reason", ""), token=token,
            agent_type=agent_type or "qa",
            evidence=anchor.get("head_evidence") or {})
    except Exception as e:  # noqa: BLE001 - 回帖失败不阻断失败收口
        log.warning(f"{log_prefix}review anchor fallback comment failed: {e}")
        return False
