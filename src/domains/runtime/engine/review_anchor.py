"""Issue #5981：PR 审查派发锚点与 pulls head 竞态的公共判定/观测/兜底。

背景（用户反馈 24114）：QA 派发固定 worktree/env head sha，PR 入队后被 push 前移，
执行时 pulls head 已前进（如 82ad380c → ff9cfdb6），锚点校验只能显式失败、产出空跑，
浪费一轮审查。

本模块提供纯函数与少量 best-effort 外壳：
- ``evaluate_anchor``：入队锚点（env/派发时 pulls head）与执行时 pulls head 的漂移判定；
- ``drift_observation`` / ``redispatch_observation`` / ``enqueue_observation``：锚点、漂移、
  同进程重试对齐、入队基线的结构化观测载荷，供事件 payload 与日志落盘（可观测要求）；
- ``compose_fallback_comment``：兜底无法对齐时的 PR 回帖正文，明确写出入队锚点 sha 与
  执行时 pulls head sha；
- ``post_fallback_pr_comment``：兜底回帖（best-effort，复用 ``_post_result_to_pr`` 通道，
  bot 身份 token 由该通道内部解析，失败只告警不阻断）；
- ``sync_env_anchor_logged`` / ``post_fallback_for_exception``：worker / direct 两条执行
  路径共用的 env 同步与兜底回帖外壳（消除重复块）。

设计边界：本模块只做判定与留痕，不改变审查口径（仍审该次 pulls head 的 base..head 增量）。
"""
from __future__ import annotations

import json

from src.kernel.config import log

# 事件 payload 观测键（幂等覆盖，供事件详情/排查读取）。
OBS_KEY_ANCHOR_ENQUEUE = "_anchor_enqueue"
OBS_KEY_ANCHOR_DRIFT = "_anchor_drift"
OBS_KEY_ANCHOR_REDISPATCH = "_anchor_redispatch"

_SHORT_LEN = 12


def same_commit(left: str, right: str) -> bool:
    """短/全 sha 判同一提交：相等或较短一方是较长一方的前缀。"""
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
    """判定入队锚点（injected）与执行时 pulls head（live）是否漂移。

    返回 ``{injected_sha, live_sha, drift, live_resolved, live_query_failed, reason}``：
    - ``drift``：两者都已解析且不是同一提交（存在 head 漂移）；
    - ``live_resolved``：执行时 pulls head 是否解析成功；
    - ``live_query_failed``：pulls get 抖动/失败（``pr_query_failed`` 前缀）。
    """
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
    """入队锚点观测载荷（写入事件 payload ``_anchor_enqueue``）。

    入队侧只锁定「本次派发把哪个 pulls head 定为基线」（delivery_sha / context_sha），
    执行时再以 pulls get 的 live head 与它比对（见 ``drift_observation``）。
    """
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
    """漂移事件观测载荷（写入事件 payload ``_anchor_drift`` + 结构化日志）。"""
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
    """同进程重试对齐观测载荷（写入事件 payload ``_anchor_redispatch``）。

    注意：这不是「重新派发一条 A2A 事件」，而是同一任务内按最新 pulls head 再对齐一次
    （上限一次，防活锁）。
    """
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
    """把任务 env 的被审 head 锚点（``GRAPE_REVIEW_HEAD_SHA``）同步到执行时 live head。

    仅在 ``delivery_info`` 已对齐（``aligned=True``）且解析出 sha 时同步——避免把未对齐
    的 sha 写进 env 造成「env 声称 X、工作区实际 Y」。返回 ``{previous, live}``（无变化时
    空 dict），便于调用方留痕。
    """
    if not isinstance(env_extra, dict) or not isinstance(delivery_info, dict):
        return {}
    if not delivery_info.get("aligned"):
        return {}
    live = (delivery_info.get("sha") or delivery_info.get("new_sha") or "").strip()
    if not live:
        return {}
    prev = (env_extra.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
    env_extra["GRAPE_REVIEW_HEAD_SHA"] = live
    ref = (delivery_info.get("ref") or "").strip()
    if ref:
        env_extra["GRAPE_REVIEW_HEAD_REF"] = ref
    if prev and same_commit(prev, live):
        return {}
    return {"previous": prev, "live": live}


def sync_env_anchor_logged(env_extra: dict, delivery_info: dict, *,
                           log_prefix: str = "") -> dict:
    """worker / direct 共用的 env 锚点同步外壳（失败只告警，不阻断执行）。"""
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
    """把观测载荷合并进事件 payload（best-effort：落库失败只告警，不阻断执行）。"""
    if not seq or not key or not isinstance(obs, dict):
        return
    try:
        from src.api.event_store import merge_event_payload
        merge_event_payload(int(seq), {key: obs})
    except Exception as e:  # noqa: BLE001 - 观测落库失败不阻断派发
        log.warning(f"review anchor: merge event payload failed seq={seq} key={key}: {e}")
    try:
        log.info(f"review anchor: {key} {json.dumps(obs, ensure_ascii=False)}")
    except Exception:  # noqa: BLE001
        log.info(f"review anchor: {key} seq={seq}")


def compose_fallback_comment(expected_sha: str, actual_sha: str, *,
                             pr_number="", reason: str = "") -> str:
    """兜底无法对齐时的 PR 回帖正文：明确写出入队锚点 sha 与执行时 pulls head sha。

    ``expected_sha`` = 入队/派发时锚点（injected），``actual_sha`` = 执行时 pulls head
    （live）——标签必须与调用方取值语义一致。
    """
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
    """兜底回帖（best-effort）：复用 ``_post_result_to_pr``，失败只告警。

    ``token`` 为空时自行解析 bot 身份 token（direct 路径无执行链 token）；
    仍解析不到则返回 ``False`` 并告警——绝不把 no-op 误报成 posted。
    """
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
    """worker / direct 共用的锚点兜底回帖外壳：仅 ``anchor_fallback`` 错误才回帖。"""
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
