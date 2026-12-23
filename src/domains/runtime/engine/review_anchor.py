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
                             pr_number="", reason: str = "") -> str:
    exp = (expected_sha or "").strip() or "-"
    act = (actual_sha or "").strip() or "-"
    _reason = (reason or "delivery_head_unrefreshable").strip()
    return (
        "锚点一致性校验未通过，本轮未产出审查结论（finding），以免在旧树上产出伪结论。\n\n"
        f"- 入队锚点 sha（派发时 pulls head）：`{exp}`\n"
        f"- 执行时 pulls head sha：`{act}`\n"
        f"- 失败原因：{_reason}\n\n"
        "说明：工作区未能对齐到执行时 `pulls get` 的 head sha（可能 PR head 在派发后持续前移）。"
        "请确认 PR head 是否仍在变化后重试。"
    )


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
                             agent_type: str = "qa") -> bool:
    if not repo_key or not pr_number:
        return False
    bot_token = _resolve_bot_token(repo_key, token)
    if not bot_token:
        log.warning(f"review anchor: fallback comment skipped (no bot token) "
                    f"repo={repo_key} pr=#{pr_number}")
        return False
    body = compose_fallback_comment(expected_sha, actual_sha,
                                    pr_number=pr_number, reason=reason)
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
            agent_type=agent_type or "qa")
    except Exception as e:  # noqa: BLE001 - 回帖失败不阻断失败收口
        log.warning(f"{log_prefix}review anchor fallback comment failed: {e}")
        return False
