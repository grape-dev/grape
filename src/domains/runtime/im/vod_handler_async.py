import json, os, re, asyncio, time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from src.kernel.config import log, WORKSPACE_DIR, SKILLS_DIR, resolve_official_skill_path
from src.api.chat_session_env import chat_repo_env
from src.domains.runtime.engine.executor import consume_stream_async
from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
from src.kernel.token_service import is_auth_401_error
from src.kernel.owner_db import db_pair
from src.domains.runtime.im.reply_limits import MAX_REPLY_CHARS
from src.kernel.user_ids import norm_uid
from src.kernel.agent_roles import agent_display_name

db, db_lock = db_pair("runtime")


if TYPE_CHECKING:
    from src.domains.runtime.im.feishu_async import BotContext, FeishuAsync


def _usage_user_id(value) -> int | str:
    return norm_uid(value or 0)


_VOD_ROLE_DEFINITION = f"""
你是项目的公共反馈入口，部署在飞书群中供所有成员提交建议和反馈。

你的核心能力：
1. 收集反馈 — 收集开发者对项目的问题、建议、痛点，记录到 Issue
2. 创建 Issue — 将确认的反馈自动创建为 GitCode Issue，标注来源 "飞书用户反馈"
3. 查询进展 — 查询 Issue/PR 当前处理状态、CI 状态、部署状态
4. 解答疑问 — 回答关于项目工作流、代码规范、团队流程等问题

你的限制：
- 不修改代码、不创建 PR、不合并代码
- 不处理个人闲聊、天气、新闻等非 DevOps 话题
- 不回复敏感信息（Token、密码、AK/SK）

回复规则：
1. 用户在群内 @你 或有明确 DevOps 问题时，必须回复
2. 始终用中文回复，简洁清晰
3. 创建的 Issue 必须在正文中标注 auto-submitted by {agent_display_name('vod')} (Feishu)
4. 不确定的问题，回复 "已记录你的反馈，我会转给相关团队处理"
5. 不要输出内部推理过程、分析步骤等英文内容
"""


def _repo_app_ids(repo_key: str) -> set:
    try:
        from src.domains.mgmt import public as _mgmt_public
        return _mgmt_public.installation_repo_app_ids_any(repo_key)
    except Exception as exc:
        log.debug(f"VOD repo app ids unavailable (repo={repo_key}): {exc}")
        return set()


def _decrypt_session_token(raw) -> str:
    val = str(raw or "")
    if not val:
        return ""
    try:
        from src.domains.mgmt.public import repo_secret_decrypt as _dec

        return _dec(val) or ""
    except Exception:
        return ""


def _get_vod_session(repo_key: str) -> dict | None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, repo_key, runtime_id, skill, skill_id, repo_gitcode_token "
                      "FROM devops_agent_session WHERE agent_type='vod' AND repo_key=?", (repo_key,))
            row = c.fetchone()
        if row:
            backend = ""
            if row[2]:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[2],))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            return {"id": row[0], "repo_key": row[1], "runtime_id": row[2] or 0, "backend": backend,
                    "skill": row[3] or "vod", "skill_id": row[4] or 0,
                    "app_ids": _repo_app_ids(repo_key),
                    "repo_gitcode_token": _decrypt_session_token(row[5])}
    except Exception:
        pass
    return None


def _get_or_create_conversation(chat_id: str, agent_session_id: str) -> dict:
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, agent_session_id, runtime_session_id FROM vod_conversations WHERE im_chat_id=?",
                      (chat_id,))
            row = c.fetchone()
            if row:
                return {"id": row[0], "agent_session_id": row[1], "runtime_session_id": row[2] or ""}
            import time
            c.execute("INSERT INTO vod_conversations (agent_session_id, im_chat_id, im_channel_name) "
                      "VALUES (?,?,?)", (agent_session_id, chat_id, ""))
            db.commit()
            conv_id = c.lastrowid
            log.info(f"VOD conv created: id={conv_id}, chat_id={chat_id[:20]}, agent_session={agent_session_id[:20]}")
            return {"id": conv_id, "agent_session_id": agent_session_id, "runtime_session_id": "", "is_new": True}
    except Exception as e:
        log.warning(f"VOD conversation error: {e}")
    return {"id": "", "agent_session_id": agent_session_id, "runtime_session_id": ""}


def _list_vod_repos(bot_app_id: str) -> list:
    try:
        from src.domains.mgmt import public as _mgmt_public
        return [{"repo_key": k} for k in _mgmt_public.installation_repo_keys_by_app_any(bot_app_id)]
    except Exception as exc:
        log.debug(f"VOD repo list unavailable (app={bot_app_id}): {exc}")
        return []


def _current_vod_repo(chat_id: str) -> str:
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT agent_session_id FROM vod_conversations WHERE im_chat_id=?", (chat_id,))
            row = c.fetchone()
            if row:
                r2 = c.execute("SELECT repo_key FROM devops_agent_session WHERE id=?", (row[0],)).fetchone()
                if r2:
                    return r2[0]
    except Exception:
        pass
    return ""


async def _send_vod_repo_card(ctx: "BotContext", egress: "FeishuAsync", chat_id: str, msg_id: str, page: int = 1) -> bool:
    from src.domains.runtime.im.handler_async import _set_pending_selection, _candidate_card, _PENDING_SELECT_PAGE_SIZE
    from src.kernel.repo_key import from_repo_key
    repos = _list_vod_repos(ctx.app_id)
    if not repos:
        return False
    bound = _current_vod_repo(chat_id)
    total_pages = max(1, -(-len(repos) // _PENDING_SELECT_PAGE_SIZE))
    page = min(max(1, page), total_pages)
    items = []
    for r in repos[(page - 1) * _PENDING_SELECT_PAGE_SIZE: page * _PENDING_SELECT_PAGE_SIZE]:
        full = from_repo_key(r["repo_key"])
        marker = "【绑定中】" if r["repo_key"] == bound else ""
        items.append(f"{full}{marker}")
    _set_pending_selection(chat_id, {"action": "vod_repo", "items": repos, "page": page})
    await egress.reply_card(ctx, msg_id, _candidate_card("📁", f"VOD 仓库列表（共 {len(repos)} 个）", items, page, total_pages, "/repo"))
    return True


async def _handle_vod_selection(ctx: "BotContext", egress: "FeishuAsync", chat_id: str, msg_id: str,
                                num: str, pending: dict):
    try:
        from src.domains.runtime.im.handler_async import _clear_pending_selection, _PENDING_SELECT_PAGE_SIZE
        from src.kernel.repo_key import from_repo_key
        if num == "0":
            _clear_pending_selection(chat_id)
            await egress.reply_card(ctx, msg_id, "**✅ 已取消选择**")
            return
        items = pending.get("items") or []
        page = int(pending.get("page") or 1)
        page_size = int(pending.get("page_size") or _PENDING_SELECT_PAGE_SIZE)
        idx = (page - 1) * page_size + (int(num) - 1)
        if idx < 0 or idx >= len(items):
            await egress.reply_card(ctx, msg_id, f"**⚠️ 无效编号 {num}**\n回复 `0` 取消。")
            return
        repo = items[idx]
        agent_session = _get_vod_session(repo["repo_key"])
        if not agent_session or ctx.app_id not in (agent_session.get("app_ids") or set()):
            await egress.reply_card(ctx, msg_id, f"**❌ 该仓库未配置当前 bot 的 {agent_display_name('vod')}**")
            return
        from src.kernel.repo_key import from_repo_key
        with db_lock:
            c = db.cursor()
            existing = c.execute("SELECT id FROM vod_conversations WHERE im_chat_id=?", (chat_id,)).fetchone()
            if existing:
                c.execute(
                    "UPDATE vod_conversations SET agent_session_id=?, runtime_session_id='' WHERE im_chat_id=?",
                    (agent_session["id"], chat_id))
            else:
                c.execute(
                    "INSERT INTO vod_conversations (agent_session_id, im_chat_id, im_channel_name) VALUES (?,?,?)",
                    (agent_session["id"], chat_id, ""))
            db.commit()
        _clear_pending_selection(chat_id)
        await egress.reply_card(ctx, msg_id, f"**✅ 已绑定 `{from_repo_key(repo['repo_key'])}`**\n后续消息将进入该仓库的 VOD 会话。")
    except Exception as e:
        log.warning(f"[VOD:{ctx.name}] selection error: {e}")
        try:
            await egress.reply_text(ctx, msg_id, f"❌ 选择处理失败: {e}")
        except Exception:
            pass


def _build_vod_prompt(evt: dict, skill_name: str, skill_path: str = "") -> str:
    from src.domains.runtime.event_store import get_issue_summary
    from src.kernel.prompt_builder import _UNTRUSTED_MEDIUM_TEXT_MAX_CHARS
    from src.kernel.prompt_untrusted import (
        sanitize_untrusted_inline,
        sanitize_untrusted_issue_text,
        sanitize_untrusted_media_analysis,
    )
    user_msg = sanitize_untrusted_issue_text(
        str(evt.get("payload", {}).get("user_message", "") or ""),
        _UNTRUSTED_MEDIUM_TEXT_MAX_CHARS)
    user_name = sanitize_untrusted_inline(str(evt.get("actor", "未知用户") or ""))
    repo = sanitize_untrusted_inline(str(evt.get("repository", "") or ""))

    parts = []
    parts.append(f"## 用户消息\n来自 {user_name} 在仓库 {repo}")
    parts.append(f"消息内容: {user_msg}")
    parts.append("")

    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo)
    summary = get_issue_summary(repo_key)
    if summary:
        parts.append(sanitize_untrusted_media_analysis(str(summary)))
        parts.append("")

    try:
        _iid = evt.get("issue_id", "") or ""
        if _iid:
            try:
                from src.api.session_store import get_issue_stage
                _st = get_issue_stage(repo_key, _iid)
                if _st:
                    parts.append(f"\n## Issue 生命周期\n当前 Issue {_iid} 处于 **{_st['stage']}** 阶段，归属 **{_st['owner_agent']}**。")
            except Exception:
                pass
        try:
            from src.api.event_archive import build_issue_context
            _ctx = build_issue_context(repo_key, _iid.lstrip("#")) if _iid else ""
            if _ctx:
                parts.append(f"\n## Issue 档案摘要\n{sanitize_untrusted_media_analysis(str(_ctx))}")
        except Exception:
            pass
    except Exception:
        pass

    _sp = skill_path or resolve_official_skill_path(skill_name) \
        or os.path.join(SKILLS_DIR, skill_name, "SKILL.md")
    parts.append(
        f"## Skill: {skill_name}\n"
        f"Skill 文件：{_sp}\n"
        f"**必须先执行**：用 read tool 读取该 SKILL.md，并严格执行其中的指令（不得跳过读取或凭名称猜测）。\n"
        f"SKILL.md 中如指引读取 references/ 目录下的文件，请按需读取后再执行。"
    )

    parts.append("## 角色定义")
    parts.append(_VOD_ROLE_DEFINITION)

    try:
        from src.kernel.prompt_builder import _apply_server_url_placeholders
        return _apply_server_url_placeholders("\n".join(parts))

    except Exception:
        return "\n".join(parts)


async def _execute_vod_agent(repo_key: str, agent_session: dict, conv: dict, evt: dict) -> str:
    runtime_session_id = conv.get("runtime_session_id", "")
    backend = agent_session.get("backend", "")
    skill = agent_session.get("skill", "vod")
    skill_path = ""
    if agent_session.get("skill_id"):
        try:
            from src.domains.mgmt.public import get_skill_path
            skill_path = get_skill_path(agent_session.get("skill_id"))
        except Exception:
            pass
    from src.kernel.token_service import resolve_repo_token
    _token_result = resolve_repo_token(repo_key)
    repo_token = _token_result.token
    if not repo_token:
        log.warning(f"VOD handler: no token for {repo_key} (expired or not configured), agent will not start")
        return f"⚠️ 仓库 {repo_key} 的 Token 已过期，{agent_display_name('vod')} 无法启动，请在设置页重新绑定 Token"

    prompt = _build_vod_prompt(evt, skill, skill_path)
    from src.kernel.repo_key import workspace_repo_dir, parse_repo_key, from_repo_key
    _provider, _, _ = parse_repo_key(repo_key)
    wsd = os.path.join(WORKSPACE_DIR, "vod", _provider or "gitcode", from_repo_key(repo_key).replace("/", "_"))
    os.makedirs(wsd, exist_ok=True)

    final_text = ""
    new_oc_sid = runtime_session_id
    exit_code = -1
    _error_detail = ""
    start_time = time.time()
    _contract_env = {}
    # VOD 真实事件来源随快照下发（空 type 键不再吞掉真值，回退 vod_signal）。
    _vod_event_type = str(evt.get("type") or evt.get("event_type") or "vod_signal").strip()
    _contract_env["DEVOPS_EVENT_TYPE"] = _vod_event_type
    _vod_actor = str(evt.get("actor") or "").strip()
    if _vod_actor:
        _contract_env["ACCOUNT"] = _vod_actor
    _vod_issue_num = str(evt.get("issue_id") or "").lstrip("#").strip()
    if _vod_issue_num:
        _contract_env["ISSUE_NUMBER"] = _vod_issue_num
    from src.domains.runtime.engine.engine_select import (
        pick_engine, engine_name, single_engine_pool_fields)
    from src.domains.runtime.engine.repo_dispatch_policy import repo_is_private
    _vod_private = bool(repo_key and repo_is_private(repo_key))
    _vod_scene, _vod_scene_uid = "", 0
    if _vod_private:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_loop_scene,
        )
        _vod_scene, _vod_scene_uid, _vod_scene_err = private_repo_loop_scene(
            repo_key, issue_id=evt.get("issue_id") or "")
        if _vod_scene_err:
            log.warning(f"[VOD agent|repo:{repo_key}] scene resolve failed "
                        f"reason_code={_vod_scene_err}")
            return (f"⚠️ 私有仓库 {repo_key} Loop 场景解析失败"
                    f"（reason_code={_vod_scene_err}），禁止降级公共 worker")
        engine_id = pick_engine(repo_key, "vod",
                                fallback_runtime_id=agent_session.get("runtime_id") or 0,
                                scene_id=_vod_scene, user_id=_vod_scene_uid) or 0
    else:
        engine_id = pick_engine(repo_key, "vod",
                                fallback_runtime_id=agent_session.get("runtime_id") or 0) or 0
    if not engine_id:
        log.warning(f"[VOD agent|repo:{repo_key}] no available engine, skip")
        return f"⚠️ 无可用引擎（该仓库 {agent_display_name('vod')} 未配置本机直连或远端引擎），请先在 Agent 配置中设置引擎。"
    _be = engine_name(engine_id) or backend
    kind = runtime_execution_kind(engine_id)
    if _vod_private and kind == EXEC_MODE_DIRECT:
        from src.domains.runtime.engine.repo_dispatch_policy import (
            private_repo_direct_block_reason,
        )
        from src.domains.runtime.engine.engine_select import (
            private_repo_failure_reason, scene_dispatch_failure_reason)
        _v_block = private_repo_direct_block_reason(
            repo_key, scene_id=_vod_scene, agent_type="vod",
            user_id=_vod_scene_uid, engine_id=engine_id)
        _v_reason_code = _v_block or private_repo_failure_reason(
            _vod_scene, "vod", repo_key=repo_key, user_id=_vod_scene_uid)
        _v_reason = scene_dispatch_failure_reason(
            _vod_scene, "vod", repo_key=repo_key, user_id=_vod_scene_uid)
        log.warning(f"[VOD agent|repo:{repo_key}] private repo direct forbidden "
                    f"engine={engine_id} reason_code={_v_reason_code}")
        return (f"⚠️ 私有仓库禁止降级本机直跑（reason_code={_v_reason_code}）："
                f"{_v_reason}")
    _mu = None
    if kind != EXEC_MODE_DIRECT:
        from src.domains.runtime.engine.service import enqueue_task, wait_task_terminal
        runtime_id = engine_id
        if runtime_id:
            _queue_repo_token = ""
            if _token_result.level == "user":
                _queue_repo_token = ""
            from src.kernel.prompt_builder import resolve_task_server_env
            tid = enqueue_task(
                agent_session_id=f"vod:{repo_key}",
                runtime_id=runtime_id,
                event_seq=None, issue_id=evt.get("issue_id", ""),
                repo_key=repo_key, agent_type="vod", skill=skill,
                prompt=prompt, cwd=wsd,
                runtime_session_id=runtime_session_id,
                event_type=_vod_event_type,
                account=repo_key, user_id=0,
                repo_gitcode_token=_queue_repo_token,
                skill_path=skill_path or "",
                skill_id=agent_session.get("skill_id", 0) or 0,
                env_extra={**resolve_task_server_env(runtime_id),
                           **chat_repo_env(repo_key), **_contract_env},
                **single_engine_pool_fields(runtime_id),
            )
            log.info(f"[VOD agent|repo:{repo_key}] enqueued task={tid} mode={kind}")
            task = await wait_task_terminal(tid)
            final_text = task.get("result_text") or ""
            exit_code = int(task.get("exit_code") or -1)
            try:
                usage = json.loads(task.get("usage_json") or "{}") or {}
                new_oc_sid = usage.get("session_id") or runtime_session_id
            except Exception:
                new_oc_sid = runtime_session_id
            log.info(f"[VOD agent|repo:{repo_key}] task done: exit={exit_code}, text_len={len(final_text)}")
        else:
            log.warning(f"[VOD agent|repo:{repo_key}] no runtime for backend={backend}, task skipped")
            final_text = ""
            exit_code = -1
    else:
        _ws_proj = os.path.join(wsd, ".project-info")
        _ws_know = os.path.join(wsd, ".knowledge")
        prompt = prompt.replace("{{PROJECT_INFO_DIR}}", _ws_proj)
        prompt = prompt.replace("{{KNOWLEDGE_DIR}}", _ws_know)
        _user_token = ""
        if _token_result.level == "user":
            _user_token = _token_result.token
        from src.domains.insight.public import master_run, new_run_id
        _mu = master_run("vod", new_run_id("vod"), engine=_be, cwd=wsd,
                        session_id=runtime_session_id,
                        attr={"repo_key": repo_key,
                              "scene_id": evt.get("payload", {}).get("im_chat_id", "") or "",
                              "agent_type": "vod",
                              "user_id": _usage_user_id(agent_session.get("user_id")),
                              "engine_id": int(engine_id or 0)})
        _mu.start()
        async for event_type, data in consume_stream_async(prompt, wsd, runtime_session_id, skill,
                                                           event_type=_vod_event_type,
                                                           backend_name=_be, account=repo_key,
                                                           bot_token=repo_token, user_token=_user_token,
                                                           agent_name=agent_display_name("vod"),
                                                           agent_label=f"[Agent:vod|repo:{repo_key}]",
                                                           repo_key=repo_key,
                                                           env_extra={**chat_repo_env(repo_key), **_contract_env}):
            _mu.feed(event_type, data)
            if event_type == "done":
                final_text = data.get("text", "")
                exit_code = data.get("exit_code", -1)
                new_sid = data.get("oc_session_id") or data.get("runtime_session_id")
                if exit_code == 0 and new_sid:
                    new_oc_sid = new_sid
                _done_errors = data.get("errors") or []
                _done_stderr = data.get("stderr") or ""
                if _done_errors:
                    _error_detail = " ".join(str(e) for e in _done_errors) + " " + str(_done_stderr)
                else:
                    _error_detail = str(_done_stderr)
                log.info(f"[VOD agent|repo:{repo_key}] done: exit={exit_code}, text_len={len(final_text)}")
            elif event_type == "error":
                log.warning(f"[VOD agent|repo:{repo_key}] error: {data}")
                _error_detail = str(data)
            elif event_type == "step_start":
                log.info(f"[VOD agent|repo:{repo_key}] {data}")
            elif event_type == "text":
                log.info(f"[VOD agent|repo:{repo_key}] TEXT: {str(data)[:200]}")
            elif event_type == "reasoning":
                log.info(f"[VOD agent|repo:{repo_key}] REASONING: {str(data)[:200]}")
            elif event_type == "tool_use":
                log.info(f"[VOD agent|repo:{repo_key}] TOOL: {str(data)[:200]}")
            elif event_type == "step_finish":
                log.info(f"[VOD agent|repo:{repo_key}] {data}")
            else:
                log.info(f"[VOD agent|repo:{repo_key}] {event_type}: {str(data)[:200]}")

    duration = time.time() - start_time

    if final_text and re.search(r'/issues/\d+', final_text):
        from src.domains.runtime.event_store import append_event, update_event_complete
        user_msg = evt.get("payload", {}).get("user_message", "")
        actor = evt.get("actor", "unknown")
        m = re.search(r'/issues/(\d+)', final_text)
        result_text = f"采纳建议创建了 Issue #{m.group(1) if m else '?'}"
        vod_issue_id = f"#{m.group(1)}" if m else "#0"
        event_seq = append_event(
            repo_key=repo_key, event_type="vod_signal", source="vod_im",
            agent_type="vod", actor=actor, title=user_msg[:100],
            issue_id=vod_issue_id, summary=result_text, payload=None,
            status="completed", result=result_text
        )
        if event_seq:
            update_event_complete(event_seq, "completed", exit_code=exit_code,
                                  duration=duration, completed_at=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                                  result=result_text)

    if _mu is not None:
        try:
            _mu.finish(session_id=new_oc_sid)
        except Exception as _ue:
            log.warning(f"[VOD agent|repo:{repo_key}] usage finish failed: {_ue}")

    chat_id = evt.get("payload", {}).get("im_chat_id", "")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE vod_conversations SET runtime_session_id=?, last_active_at=datetime('now') WHERE im_chat_id=?",
                      (new_oc_sid, chat_id))
            db.commit()
    except Exception:
        pass

    if exit_code != 0 and repo_key and _error_detail:
        _err_lower = _error_detail.lower()
        _is_401 = is_auth_401_error(_err_lower)
        if _is_401:
            try:
                from src.kernel.token_service import detect_and_mark_repo_token_expired
                _vod_error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                if _vod_error_code:
                    log.warning(f"VOD handler: token expired during direct exec (error_code={_vod_error_code}), repo={repo_key}")
            except Exception as _ve:
                log.warning(f"VOD handler: post-exec 401 detect failed: {_ve}")

    return final_text.strip() if final_text else "处理完成，但未生成回复"


async def process_vod_async(ctx: "BotContext", egress: "FeishuAsync", parsed: dict):
    try:
        if parsed.get("type") != "message":
            return
        text = parsed.get("text", "")
        chat_id = parsed.get("chat_id", "")
        msg_id = parsed.get("message_id", "")
        sender_open_id = parsed.get("sender_open_id", "")

        if not text or not chat_id:
            return

        text = text.strip()
        log.info(f"[VOD:{ctx.name}] msg from {sender_open_id[:20]}: {text[:100]}")

        try:
            await egress.add_reaction(ctx, msg_id, "OK")
        except Exception:
            pass

        cmd_parts = text.split()
        cmd = cmd_parts[0].lower() if cmd_parts else ""

        if text.isdigit():
            from src.domains.runtime.im.handler_async import _get_pending_selection
            pending = _get_pending_selection(chat_id)
            if pending and pending.get("action") == "vod_repo":
                await _handle_vod_selection(ctx, egress, chat_id, msg_id, text, pending)
                return

        if cmd == "/help":
            await egress.reply_card(ctx, msg_id,
                "**🤖 VOD Bot 命令**\n"
                "/repo — 列出并绑定仓库（回复编号）\n"
                "/where — 当前位置\n"
                "/help — 本帮助\n\n"
                "回复数字选择 · `0` 取消")
            return

        if cmd in ("/where", "/status"):
            repo = _current_vod_repo(chat_id)
            if repo:
                await egress.reply_card(ctx, msg_id, f"**📍 当前位置**\n仓库：`{repo}`")
            else:
                await egress.reply_card(ctx, msg_id, "**📍 当前位置**\n仓库：未绑定（回复 `/repo` 选择绑定）")
            return

        if cmd == "/repo":
            if await _send_vod_repo_card(ctx, egress, chat_id, msg_id, 1):
                return
            await egress.reply_card(ctx, msg_id, "**📁 当前 bot 名下暂无已配置 VOD 的仓库**\n请联系管理员配置。")
            return

        if cmd == "/bind" and len(cmd_parts) >= 2:
            repo_key = cmd_parts[1]
            agent_session = _get_vod_session(repo_key)
            if not agent_session:
                await egress.reply_text(ctx, msg_id, f"❌ 仓库 `{repo_key}` 未配置 {agent_display_name('vod')}")
                return
            if ctx.app_id not in (agent_session.get("app_ids") or set()):
                await egress.reply_text(ctx, msg_id, f"❌ 仓库使用了其他机器人凭证")
                return
            _get_or_create_conversation(chat_id, agent_session["id"])
            await egress.reply_text(ctx, msg_id, f"✅ 已绑定 `{repo_key}`")
            return

        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT agent_session_id, runtime_session_id FROM vod_conversations WHERE im_chat_id=?",
                          (chat_id,))
                row = c.fetchone()
        except Exception as e:
            log.warning(f"[VOD:{ctx.name}] conv query error: {e}")
            row = None

        log.info(f"[VOD:{ctx.name}] chat_id={chat_id[:30]}, conv_row={row}")

        if not row:
            repos = _list_vod_repos(ctx.app_id)
            log.info(f"[VOD:{ctx.name}] no conv, vod_repos={[r['repo_key'] for r in repos]}")
            if len(repos) == 0:
                await egress.reply_card(ctx, msg_id, "**⚠️ 未绑定仓库**\n当前 bot 名下暂无已配置 VOD 的仓库，请联系管理员配置。")
                return
            elif len(repos) == 1:
                agent_session = _get_vod_session(repos[0]["repo_key"])
                if agent_session:
                    conv = _get_or_create_conversation(chat_id, agent_session["id"])
                    await egress.reply_card(ctx, msg_id, f"**✅ 已自动绑定**\n`{repos[0]['repo_key']}`")
                    row = (agent_session["id"], conv["runtime_session_id"])
                else:
                    await egress.reply_card(ctx, msg_id, "**❌ 自动绑定失败**")
                    return
            else:
                if await _send_vod_repo_card(ctx, egress, chat_id, msg_id, 1):
                    return
                await egress.reply_card(ctx, msg_id, "**⚠️ 未绑定仓库**\n请联系管理员配置。")
                return

        agent_session_id = row[0]
        runtime_session_id = row[1] or ""

        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT repo_key, runtime_id, skill, skill_id, repo_gitcode_token FROM devops_agent_session WHERE id=?",
                          (agent_session_id,))
                session_row = c.fetchone()
        except Exception:
            session_row = None

        if not session_row:
            log.warning(f"[VOD:{ctx.name}] agent_session_id={agent_session_id} not found, auto-rebind")
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM vod_conversations WHERE im_chat_id=?", (chat_id,))
                db.commit()
            repos = _list_vod_repos(ctx.app_id)
            if len(repos) == 0:
                await egress.reply_text(ctx, msg_id, "❌ 未绑定仓库，请联系管理员配置")
                return
            agent_session = _get_vod_session(repos[0]["repo_key"])
            if not agent_session:
                await egress.reply_text(ctx, msg_id, "❌ 自动绑定失败")
                return
            conv = _get_or_create_conversation(chat_id, agent_session["id"])
            agent_session_id = agent_session["id"]
            runtime_session_id = ""
            repo_key = repos[0]["repo_key"]
            agent_session = {"backend": agent_session.get("backend", ""),
                             "skill": agent_session.get("skill", "vod"),
                             "skill_id": agent_session.get("skill_id", 0) or 0,
                             "repo_gitcode_token": agent_session.get("repo_gitcode_token", "")}
        else:
            repo_key = session_row[0]
            backend = ""
            if session_row[1]:
                with db_lock:
                    c = db.cursor()
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (session_row[1],))
                    brow = c.fetchone()
                    if brow and brow[0]:
                        backend = brow[0]
            agent_session = {"backend": backend, "skill": session_row[2] or "vod",
                             "skill_id": session_row[3] or 0,
                             "repo_gitcode_token": _decrypt_session_token(session_row[4])}

        evt = {
            "type": "vod_signal", "repository": repo_key, "source": "vod_im",
            "actor": sender_open_id[:20] if sender_open_id else "unknown",
            "branch": "",
            "payload": {"user_message": text, "im_chat_id": chat_id, "im_sender_id": sender_open_id},
        }

        reply = await _execute_vod_agent(repo_key, agent_session, {"id": 0, "runtime_session_id": runtime_session_id}, evt)

        if reply == "SKIP":
            pass
        elif reply:
            await egress.reply_card(ctx, msg_id, reply[:MAX_REPLY_CHARS], title=agent_display_name("vod"), template="green")
        else:
            await egress.reply_card(ctx, msg_id, "⚠️ 处理完成但未生成回复，请稍后重试或换个说法。", title=agent_display_name("vod"), template="green")

    except Exception as e:
        log.error(f"[VOD:{ctx.name}] process error: {e}")
        try:
            if msg_id:
                await egress.reply_text(ctx, msg_id, "❌ 处理消息时出错")
        except Exception:
            pass