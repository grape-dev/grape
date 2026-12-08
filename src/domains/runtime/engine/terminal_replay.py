"""Issue #5304：终态单（cancelled/failed）cancel+resume 后追补消息的按 seq 去重补投。

背景：终态单在 cancelled/failed 期间收到的用户评论无法派发给 agent（
``_resolve_issue_stage_agent`` 对 cancelled 直接返回空路由）。这些消息此前
仅作为无路由事件被丢弃，resume 拉回后也无从补投。

修复：
- 派发入口对 cancelled/failed 单的用户评论按「待补投」落一行 ``events``
  （status='skipped'，payload ``_terminal_suppressed.reason=issue_terminal_pending``）；
- resume 时 ``replay_terminal_comments`` 按事件 **seq** 去重，把尚未补投的消息
  合并成一条 a2a 事件派发给恢复目标 agent；
- 补投成功后才把源事件标记 ``replayed=True``（失败保留，下次 resume 重试），
  以此实现「按 seq 去重、不重复投递、不静默丢消息」。
"""
from __future__ import annotations

import json

from src.kernel.config import log

PENDING_REASON = "issue_terminal_pending"


def _ident_variants(issue_number) -> tuple:
    _s = str(issue_number or "").strip().lstrip("#")
    if not _s:
        return ()
    return tuple(dict.fromkeys([f"#{_s}", _s]))


def _extract_note(payload: dict) -> str:
    """从评论事件 payload 提取用户消息正文（兼容 GitCode/GitHub 形态）。"""
    if not isinstance(payload, dict):
        return ""
    oa = payload.get("object_attributes") or {}
    if isinstance(oa, dict) and oa.get("note"):
        return str(oa.get("note"))
    comment = payload.get("comment") or {}
    if isinstance(comment, dict) and comment.get("body"):
        return str(comment.get("body"))
    return str(payload.get("note") or payload.get("body") or "")


def _suppressed_meta(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    meta = payload.get("_terminal_suppressed")
    return meta if isinstance(meta, dict) else {}


def list_pending_terminal_comments(repo_key: str, issue_ref) -> list:
    """列出尚未补投的终态追补评论，按 seq 升序（去重与顺序的权威来源）。"""
    # Issue #3857：events 归 runtime 域，本模块可能被非 runtime 进程加载，
    # 必须走 owner 域连接（db_pair("runtime")），不得用进程库。
    from src.kernel.owner_db import db_pair
    from src.kernel.issue_ident import card_ident_number

    db, db_lock = db_pair("runtime")
    num = card_ident_number(issue_ref)
    variants = _ident_variants(num)
    if not repo_key or not variants:
        return []
    _ph = ",".join("?" for _ in variants)
    out = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload FROM events WHERE repo_key=? "
                f"AND issue_id IN ({_ph}) AND event_type='issue_comment' "
                "AND status='skipped' AND payload LIKE ? ORDER BY seq ASC",
                (repo_key, *variants, f"%{PENDING_REASON}%"))
            # 游标读回也在锁内完成，避免锁外并发修改游标结果（Minor 游标并发风险）。
            rows = c.fetchall()
        for seq, raw in rows:
            try:
                payload = json.loads(raw or "{}")
            except Exception:
                payload = {}
            meta = _suppressed_meta(payload)
            if meta.get("reason") != PENDING_REASON or meta.get("replayed"):
                continue
            note = _extract_note(payload).strip()
            if not note:
                continue
            out.append({"seq": int(seq), "note": note,
                        "comment_id": str(meta.get("comment_id") or "")})
    except Exception as e:
        log.warning(f"terminal replay: list pending failed {repo_key}/#{num}: {e}")
        return []
    return out


def _mark_replayed(repo_key: str, seqs: list, replay_seq: int) -> int:
    """把已补投的源事件标记 replayed（保留原 payload 其余字段）。返回标记行数。"""
    # Issue #3857：events 归 runtime 域，走 owner 域连接（同 list_pending_*）。
    from src.kernel.owner_db import db_pair

    if not seqs:
        return 0
    db, db_lock = db_pair("runtime")
    marked = 0
    try:
        with db_lock:
            c = db.cursor()
            for seq in seqs:
                row = c.execute("SELECT payload FROM events WHERE seq=?",
                                (int(seq),)).fetchone()
                if not row:
                    continue
                try:
                    payload = json.loads(row[0] or "{}")
                except Exception:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                meta = payload.get("_terminal_suppressed")
                if not isinstance(meta, dict):
                    meta = {}
                meta["replayed"] = True
                meta["replay_seq"] = int(replay_seq or 0)
                payload["_terminal_suppressed"] = meta
                c.execute("UPDATE events SET payload=? WHERE seq=?",
                          (json.dumps(payload, ensure_ascii=False), int(seq)))
                marked += 1
            db.commit()
    except Exception as e:
        log.warning(f"terminal replay: mark replayed failed seqs={seqs}: {e}")
        return 0
    return marked


def _mark_event_failed(seq: int, reason: str) -> None:
    """补投派发失败时把 a2a 事件落 failed，避免遗留永远 running 的事件。"""
    if int(seq or 0) <= 0:
        return
    try:
        from src.api.event_store import update_event_status
        update_event_status(int(seq), "failed", result=str(reason or "")[:200])
    except Exception as e:
        log.warning(f"terminal replay: mark event {seq} failed error: {e}")


_CONTEXT_LIMIT = 1800


def _batch_pending(pending: list, limit: int = _CONTEXT_LIMIT) -> list:
    """把待补投消息按合并上下文 ≤ ``limit`` 字符分批。

    每条消息整条纳入（不做正文截断），超长单条自成一批——保证「不静默丢消息」。
    返回 ``[[pending_item, ...], ...]``，各批 seq 互不重叠。
    """
    batches = []
    cur = []
    cur_len = 0
    for p in pending:
        line_len = len(f"[追补消息 seq={p['seq']}] {p['note']}")
        sep = 1 if cur else 0
        if cur and cur_len + sep + line_len > limit:
            batches.append(cur)
            cur = []
            cur_len = 0
            sep = 0
        cur.append(p)
        cur_len += sep + line_len
    if cur:
        batches.append(cur)
    return batches


def _replay_batch(repo_key: str, num, target_agent: str, scene_id: str,
                  batch: list) -> dict:
    """把一批待补投消息合并成一条 a2a 事件派发，成功后仅标记该批 seq。

    返回 ``{"ok": bool, "replayed": n, "replay_seq": seq, "reason": str}``。
    ``ok=False`` 表示该批派发失败，源消息保持待补投、下次 resume 重试。
    """
    out = {"ok": False, "replayed": 0, "replay_seq": 0, "reason": ""}
    seqs = [p["seq"] for p in batch]
    lines = [f"[追补消息 seq={p['seq']}] {p['note']}" for p in batch]
    context = "\n".join(lines)
    idem = f"terminal-replay:{num}:{target_agent}:{','.join(str(s) for s in seqs)}"[:128]
    try:
        from src.kernel.repo_key import from_repo_key
        from src.api.event_store import append_event
        from src.domains.runtime.pipeline.event_pipeline import (
            resolve_skill_from_pipeline,
        )
        repository = from_repo_key(repo_key) or repo_key
        payload = {
            "repository": repository,
            "account": repository,
            "issue_number": str(num),
            "context": context,
            "_terminal_replay": True,
            "replay_of_seqs": seqs,
        }
        seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=f"终态追补消息补投: {target_agent}",
            issue_id=f"#{num}", source="a2a", agent_type=target_agent,
            summary=f"A2A: → {target_agent}（终态 resume 追补 {len(seqs)} 条，按 seq 去重）",
            payload=payload, status="running", idempotency_key=idem)
        if seq == 0:
            out["reason"] = "append_event_failed"
            return out
        # 幂等命中（<0）不能再直接放弃：既有补投事件可能是上次派发失败的残留
        # （running/failed），必须读回它并按其状态重派，否则同 seqs 永远走
        # append_event_skipped、遗留 running 事件且源消息永不补投。
        replay_seq = abs(seq)
        if seq < 0:
            from src.api.event_store import find_event_by_idempotency_key
            _existing = find_event_by_idempotency_key(repo_key, idem) or {}
            _st = str(_existing.get("status") or "")
            if _st == "completed":
                # 已成功补投，仅补做源消息标记（成功后崩溃的窗口）
                marked = _mark_replayed(repo_key, seqs, replay_seq)
                out["replayed"] = marked
                out["replay_seq"] = replay_seq
                out["reason"] = "idempotent_completed"
                out["ok"] = True
                return out
            if _st in ("failed", "cancelled"):
                # 终态保护会挡 failed→running 之外的覆盖，这里用 redispatch 语义
                # 复位为 running（清旧 result/exit_code 并重抢守卫）让本次重派成为
                # 明确的新一轮。
                from src.api.event_store import reset_event_terminal
                reset_event_terminal(replay_seq)
        skill = ""
        try:
            skill = resolve_skill_from_pipeline(repo_key, target_agent, scene_id) or ""
        except Exception as _se:
            log.warning(f"terminal replay: resolve skill failed {repo_key}/{target_agent}: {_se}")
        evt = {"type": "a2a_event", "repository": repository,
               "issue_id": f"#{num}", "issue_number": str(num),
               "payload": payload, "_a2a_context": context}
        from src.api.a2a_dispatch import run_a2a_dispatch
        try:
            res = run_a2a_dispatch(
                repo_key, replay_seq, target_agent, evt, skill_name=skill,
                skill_id=0, skill_path="", issue_number=str(num),
                repository=repository, ref_seq=0, allow_queue=False)
        except Exception as _de:
            _fail_reason = f"dispatch error: {_de}"
            _mark_event_failed(replay_seq, _fail_reason)
            out["reason"] = f"error:{_de}"
            out["replay_seq"] = replay_seq
            return out
        ok = isinstance(res, dict) and res.get("status") == "ok" \
            and int(res.get("seq") or 0) == int(replay_seq)
        if not ok:
            _fail_reason = f"dispatch_not_ok:{str(res)[:120]}"
            _mark_event_failed(replay_seq, _fail_reason)
            out["reason"] = _fail_reason
            out["replay_seq"] = replay_seq
            return out
        marked = _mark_replayed(repo_key, seqs, replay_seq)
        out["replayed"] = marked
        out["replay_seq"] = replay_seq
        out["ok"] = True
        log.info(f"terminal replay: {repo_key}/#{num} -> {target_agent} "
                 f"replayed={marked} seqs={seqs} new_seq={replay_seq}")
        return out
    except Exception as e:
        log.warning(f"terminal replay batch failed {repo_key}/#{num} -> {target_agent}: {e}")
        out["reason"] = f"error:{e}"
        return out


def replay_terminal_comments(repo_key: str, issue_ref, target_agent: str,
                             scene_id: str = "") -> dict:
    """按 seq 去重补投终态追补消息到恢复目标 agent。

    多条待补投消息按合并上下文 ≤1800 字符分批，每批派发一条 a2a 事件、只在
    该批成功后标记对应 seq；被分到后续批次的消息不会因前批成功而被误标已补投，
    避免「截断+全量标记」导致静默丢消息。

    返回 ``{"replayed": n, "replay_seq": seq, "reason": str}``。
    ``replayed`` 为本次成功补投的源消息条数（幂等重入返回 0）。
    """
    out = {"replayed": 0, "replay_seq": 0, "reason": ""}
    if not target_agent:
        out["reason"] = "no_target_agent"
        return out
    pending = list_pending_terminal_comments(repo_key, issue_ref)
    if not pending:
        out["reason"] = "no_pending"
        return out
    from src.kernel.issue_ident import card_ident_number
    num = card_ident_number(issue_ref)
    if not num:
        out["reason"] = "not_issue"
        return out
    total = 0
    last_replay_seq = 0
    for batch in _batch_pending(pending):
        r = _replay_batch(repo_key, num, target_agent, scene_id, batch)
        total += int(r.get("replayed") or 0)
        if int(r.get("replay_seq") or 0) > 0:
            last_replay_seq = int(r.get("replay_seq") or 0)
        if not r.get("ok"):
            # 该批失败：已成功的批次已标记；本批及后续批次保持待补投，下次 resume 重试。
            out["replayed"] = total
            out["replay_seq"] = last_replay_seq
            out["reason"] = r.get("reason") or "dispatch_failed"
            return out
    out["replayed"] = total
    out["replay_seq"] = last_replay_seq
    return out
