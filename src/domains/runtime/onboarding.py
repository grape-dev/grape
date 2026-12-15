import os
import json

from src.kernel.config import log, CONFIG_DIR
from src.kernel.session_manager import db, db_lock


# 引导任务类型（模板配置可扩展，此处仅作默认标题派生/兜底说明，不写全量枚举）
_DEFAULT_TITLES = {
    "experience": "引导·快速部署体验",
    "dev": "引导·二次开发",
}

OBJECT_FORMAT_BLOCK_REASON = "SHA256_OBJECT_FORMAT_UNSUPPORTED"
OBJECT_FORMAT_MIGRATION_GUIDANCE = (
    "当前 worker 运行环境不支持 SHA-256 对象格式仓库。请将 worker 节点 git 升级到 "
    "2.29 及以上后重试纳管；或在代码托管平台保持/迁移为 SHA-1 仓库"
    "（上游不支持 SHA-256→SHA-1 就地转换，需重建仓库）。"
)


def _repo_bot_token(repo_key: str) -> str:
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).bot_token or ""
    except Exception:  # noqa: BLE001 - 本地无登记行时无法取令牌（按未检出处理）
        return ""


def preflight_object_format(repo_key: str, token: str = "") -> dict:
    from src.domains.runtime.engine import repogit as _rg
    if not token:
        token = _repo_bot_token(repo_key)
    try:
        remote_format = _rg.detect_remote_object_format(repo_key, token=token)
    except Exception as e:  # noqa: BLE001 - 检出异常不阻断纳管
        log.warning(f"[Onboarding|repo:{repo_key}] object format detect failed: {e}")
        remote_format = ""
    version = _rg.git_version_tuple()
    supported = _rg.object_format_supported(
        remote_format or _rg.OBJECT_FORMAT_SHA1, version=version)
    blocked = (remote_format == _rg.OBJECT_FORMAT_SHA256 and not supported)
    version_text = ("" if version == (0, 0, 0)
                    else ".".join(str(x) for x in version))
    return {
        "ok": not blocked,
        "repo_key": repo_key,
        "remote_object_format": remote_format,
        "git_version": version_text,
        "git_supported": supported,
        "reason": OBJECT_FORMAT_BLOCK_REASON if blocked else "",
        "message": ("暂不支持 SHA-256 对象格式仓库纳管" if blocked else ""),
        "migration": OBJECT_FORMAT_MIGRATION_GUIDANCE if blocked else "",
    }


def _is_onboarded(repo_key: str) -> bool:
    from src.domains.mgmt.public import get_meta_value
    return get_meta_value(f"onboarded:{repo_key}") == "1"


def _mark_onboarding_started(repo_key: str):
    from src.domains.mgmt.public import set_meta_value
    set_meta_value(f"onboarded:{repo_key}", "1")


def _mark_task_done(repo_key: str, task_type: str):
    from src.domains.mgmt.public import set_meta_value
    set_meta_value(f"onboarded_task:{repo_key}:{task_type}", "1")


def _task_done(repo_key: str, task_type: str) -> bool:
    from src.domains.mgmt.public import get_meta_value
    return get_meta_value(f"onboarded_task:{repo_key}:{task_type}") == "1"


def clear_onboarding_mark(repo_key: str):
    try:
        from src.kernel.session_manager import db, db_lock
        keys = [f"onboarded:{repo_key}"]
        if repo_key.startswith("gitcode:"):
            keys.append(f"onboarded:{repo_key[8:]}")
        with db_lock:
            c = db.cursor()
            ph = ",".join("?" for _ in keys)
            c.execute(f"DELETE FROM meta WHERE `key` IN ({ph})", keys)
            if c.rowcount:
                log.info(f"onboarding: cleared stale mark(s) for new repo {repo_key}: {c.rowcount}")
            db.commit()
    except Exception as e:
        log.warning(f"onboarding: clear mark failed for {repo_key}: {e}")


def _probe_existing_tables(c) -> set:
    try:
        rows = c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r[0] for r in rows}
    except Exception:
        try:
            rows = c.execute("SHOW TABLES").fetchall()
            return {list(r)[-1] for r in rows}
        except Exception:
            return set()


def cleanup_stale_repo_data(repo_key: str):
    try:
        from src.kernel.session_manager import db, db_lock
        keys = [repo_key]
        if repo_key.startswith("gitcode:"):
            keys.append(repo_key[8:])
        else:
            keys.append(f"gitcode:{repo_key}")
        keys = list(dict.fromkeys(k for k in keys if k))

        with db_lock:
            c = db.cursor()
            ph = ",".join("?" for _ in keys)
            total = 0
            try:
                c.execute(
                    f"DELETE FROM vod_conversations WHERE agent_session_id IN "
                    f"(SELECT id FROM devops_agent_session WHERE repo_key IN ({ph}))",
                    keys,
                )
                total += c.rowcount
            except Exception:
                pass
            try:
                c.execute(f"SELECT id FROM chat_conversations WHERE repo_key IN ({ph})", keys)
                conv_ids = [r[0] for r in c.fetchall()]
                if conv_ids:
                    cid_ph = ",".join("?" for _ in conv_ids)
                    c.execute(f"DELETE FROM chat_messages WHERE conversation_id IN ({cid_ph})", conv_ids)
                    total += c.rowcount
            except Exception:
                pass
            _existing = _probe_existing_tables(c)
            for tbl in (
                "events", "event_skipped", "chat_conversations", "chat_agent_session",
                "repo_im_group_binding", "pipeline_instances", "devops_agent_session",
                "issue_agent_session", "issue_state", "agent_tasks",
            ):
                if tbl not in _existing:
                    continue
                try:
                    c.execute(f"DELETE FROM {tbl} WHERE repo_key IN ({ph})", keys)
                    total += c.rowcount
                except Exception as e:
                    log.warning(f"cleanup_stale_repo_data: {tbl} failed: {e}")
            try:
                c.execute(
                    f"DELETE FROM skill WHERE scope='repo' AND owner_id IN ({ph})",
                    keys,
                )
                total += c.rowcount
            except Exception:
                pass
            # 5. onboarding 幂等标记
            try:
                _ob_keys = []
                for k in keys:
                    _ob_keys.append(f"onboarded:{k}")
                    # task 级完成标记：onboarded_task:{repo}:{type}
                    # 前缀相等而非 LIKE：k 里可能带下划线，`_` 是 LIKE 单字符通配符
                    _pfx = f"onboarded_task:{k}:"
                    c.execute("SELECT `key` FROM meta WHERE substr(`key`, 1, ?) = ?",
                              (len(_pfx), _pfx))
                    _ob_keys += [r[0] for r in c.fetchall()]
                _ob_ph = ",".join("?" for _ in _ob_keys)
                if _ob_keys:
                    c.execute(f"DELETE FROM meta WHERE `key` IN ({_ob_ph})", _ob_keys)
                    total += c.rowcount
            except Exception:
                pass
            db.commit()
            if total:
                log.info(f"cleanup_stale_repo_data: cleaned {total} rows for {repo_key}")
    except Exception as e:
        log.warning(f"cleanup_stale_repo_data: failed for {repo_key}: {e}")


def _load_completed_tasks(repo_key: str, tasks: list) -> list:
    return [t.get("type", "") for t in tasks if t.get("type") and _task_done(repo_key, t["type"])]


def _load_onboarding_template(repo_key: str, scene_id: str = "", template_id: str = "") -> list:
    def _extract(data: dict) -> list:
        if not isinstance(data, dict):
            return []
        if scene_id and isinstance(data.get(scene_id), dict):
            seg = data[scene_id]
        elif isinstance(data.get("default"), dict):
            seg = data["default"]
        elif isinstance(data.get("tasks"), list):
            seg = data
        else:
            seg = {}
        seg = seg or {}
        return seg.get("tasks", []) if isinstance(seg.get("tasks"), list) else []

    def _normalize(raw_tasks: list) -> list:
        out = []
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            _type = str(t.get("type", "") or "").strip()
            _title = str(t.get("title", "") or "").strip()
            _desc = str(t.get("description", "") or "").strip()
            if not _type:
                continue
            if not _title:
                _title = _DEFAULT_TITLES.get(_type, "")
            if not _title:
                continue
            labels = t.get("labels") or []
            if not isinstance(labels, list):
                labels = []
            out.append({"type": _type, "title": _title, "description": _desc,
                        "labels": [str(x) for x in labels if str(x).strip()]})
        return out

    try:
        from src.kernel.repo_key import workspace_repo_dir
        _repo_root = workspace_repo_dir(repo_key)
        _p = os.path.join(_repo_root, "onboarding-tasks.json")
        if os.path.isfile(_p):
            try:
                with open(_p, encoding="utf-8") as f:
                    data = json.load(f)
                tasks = _normalize(_extract(data))
                if tasks:
                    log.info(f"[Onboarding|repo:{repo_key}] use repo custom template: {_p}")
                    return tasks
            except Exception as e:
                log.warning(f"[Onboarding|repo:{repo_key}] repo template parse failed ({_p}): {e}")
    except Exception as e:
        log.warning(f"[Onboarding|repo:{repo_key}] repo custom template check failed: {e}")

    if template_id:
        try:
            from src.kernel.config import EXAMPLE_DIR
            _p = os.path.join(EXAMPLE_DIR, template_id, "onboarding-tasks.json")
            if os.path.isfile(_p):
                try:
                    with open(_p, encoding="utf-8") as f:
                        data = json.load(f)
                    tasks = _normalize(_extract(data))
                    if tasks:
                        log.info(f"[Onboarding|repo:{repo_key}] use template source: {_p}")
                        return tasks
                except Exception as e:
                    log.warning(f"[Onboarding|repo:{repo_key}] template source parse failed ({_p}): {e}")
        except Exception as e:
            log.warning(f"[Onboarding|repo:{repo_key}] template source check failed: {e}")

    try:
        _path = os.path.join(CONFIG_DIR, "onboarding-templates.json")
        with open(_path, encoding="utf-8") as f:
            data = json.load(f)
        return _normalize(_extract(data))
    except Exception as e:
        log.warning(f"[Onboarding|repo:{repo_key}] default template load failed: {e}")
        return []


def _create_onboarding_tasks(repo_key: str, owner: str, template_id: str = "") -> dict:
    _preflight = preflight_object_format(repo_key)
    if not _preflight.get("ok"):
        log.warning(f"[Onboarding|repo:{repo_key}] blocked: "
                    f"reason={_preflight.get('reason')} "
                    f"remote_object_format={_preflight.get('remote_object_format') or '-'} "
                    f"git_version={_preflight.get('git_version') or '-'} "
                    f"guidance={_preflight.get('migration')}")
        return dict(_preflight, created=0)
    from src.domains.runtime.routes.tasks import create_standard_task
    task_defs = _load_onboarding_template(repo_key, template_id=template_id)
    if not task_defs:
        log.info(f"[Onboarding|repo:{repo_key}] 无 onboarding 任务模板，跳过")
        return {"ok": False, "reason": "no_onboarding_template", "created": 0}
    bot_token = _repo_bot_token(repo_key)
    if not bot_token:
        log.warning(f"[Onboarding|repo:{repo_key}] 无仓库 bot token，跳过 onboarding 任务创建")
        return {"ok": False, "reason": "no_bot_token", "created": 0}
    pending = [t for t in task_defs if not _task_done(repo_key, t["type"])]
    if not pending:
        log.info(f"[Onboarding|repo:{repo_key}] 全部 onboarding 任务已完成，跳过")
        return {"ok": True, "reason": "already_complete", "created": 0}
    _mark_onboarding_started(repo_key)
    _repo_scene = ""
    try:
        from src.domains.mgmt.public import get_repo_scene
        _repo_scene = get_repo_scene(repo_key) or ""
    except Exception:
        pass
    # 解析 scene_user_id（owner → user_id）
    # Issue #4486：解析不出时不要写 0 —— 先回退目标场景归属人，仍无则传 None
    # 保留旧值（新建为空），避免后续任务 user_id=0 在个人引擎池里永久认领不到。
    _scene_uid = ""
    try:
        from src.domains.runtime.routes.tasks import _get_user_id_by_gitcode
        _scene_uid = _get_user_id_by_gitcode(owner, repo_key) or ""
    except Exception:
        pass
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
        _scene_uid = resolve_scene_owner_uid(
            repo_key, _repo_scene, candidates=(owner,),
            preferred_uid=_scene_uid) or None
    except Exception:
        _scene_uid = _scene_uid or None
    ok_count = 0
    for t in pending:
        _type, _title, _desc, _labels = t["type"], t["title"], t["description"], t["labels"]
        try:
            r = create_standard_task(repo_key, _title, _desc, bot_token, assignee=owner, labels=_labels)
        except Exception as e:
            log.warning(f"[Onboarding|repo:{repo_key}] create task type={_type} failed: {e}")
            continue
        if r and r.get("ok"):
            _mark_task_done(repo_key, _type)
            ok_count += 1
            log.info(f"[Onboarding|repo:{repo_key}] 任务已创建 type={_type} issue=#{r.get('issue_number')} "
                     f"created={'yes' if r.get('created') else 'reuse'}")
            if _repo_scene:
                try:
                    from src.api.session_store import set_issue_scene
                    set_issue_scene(repo_key, f"#{r['issue_number']}", _repo_scene, scene_user_id=_scene_uid)
                    log.info(f"[Onboarding|repo:{repo_key}] issue #{r['issue_number']} scene_id={_repo_scene}")
                except Exception as _se:
                    log.warning(f"[Onboarding|repo:{repo_key}] set_issue_scene failed for #{r['issue_number']}: {_se}")
        else:
            log.warning(f"[Onboarding|repo:{repo_key}] task type={_type} create failed: {r}")
    if ok_count == len(task_defs):
        log.info(f"[Onboarding|repo:{repo_key}] 全部 {ok_count} 个 onboarding 任务就绪")
    return {"ok": ok_count == len(task_defs), "reason": "" if ok_count == len(task_defs)
            else "partial_create_failed", "created": ok_count, "total": len(task_defs)}


def trigger_onboarding(repo_key: str, owner: str, template_id: str = "") -> dict:
    try:
        return _create_onboarding_tasks(repo_key, owner, template_id=template_id)
    except Exception as e:
        log.warning(f"[Onboarding|repo:{repo_key}] trigger failed: {e}")
        return {"ok": False, "reason": "onboarding_trigger_failed", "message": str(e),
                "migration": "", "created": 0}


def retry_onboarding_task(repo_key: str, owner: str, task_type: str) -> dict:
    _preflight = preflight_object_format(repo_key)
    if not _preflight.get("ok"):
        return {"ok": False, "reason": _preflight.get("reason") or OBJECT_FORMAT_BLOCK_REASON,
                "message": _preflight.get("message") or "",
                "migration": _preflight.get("migration") or ""}
    task_defs = _load_onboarding_template(repo_key)
    target = next((t for t in task_defs if t.get("type") == task_type), None)
    if not target:
        return {"ok": False, "reason": f"task type not in template: {task_type}"}
    if _task_done(repo_key, task_type):
        return {"ok": True, "reason": "task already complete, no retry needed"}
    from src.domains.runtime.routes.tasks import create_standard_task
    bot_token = _repo_bot_token(repo_key)
    if not bot_token:
        return {"ok": False, "reason": "no repo bot token"}
    try:
        r = create_standard_task(repo_key, target["title"], target["description"],
                                 bot_token, assignee=owner, labels=target["labels"])
    except Exception as e:
        log.warning(f"[Onboarding|repo:{repo_key}] retry type={task_type} failed: {e}")
        return {"ok": False, "reason": str(e)}
    if r and r.get("ok"):
        _mark_task_done(repo_key, task_type)
        return {"ok": True, "issue_number": r.get("issue_number"), "reason": ""}
    return {"ok": False, "reason": str(r)}