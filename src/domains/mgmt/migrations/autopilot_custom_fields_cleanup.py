from __future__ import annotations

import json

TABLE_TASK = "autopilot_tasks"
TABLE_SCENE = "devops_pipeline_scene"


def _table_exists(c, table: str) -> bool:
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        row = c.execute(
            "SELECT table_name FROM information_schema.tables "
            f"WHERE table_schema=DATABASE() AND table_name='{table}'").fetchone()
    else:
        row = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return bool(row)


def is_invalid_custom_field(f) -> bool:
    from src.kernel.scene_custom_env import custom_env_error

    if not isinstance(f, dict):
        return True
    return bool(custom_env_error(str(f.get("name") or "")))


def _clean_fields(raw_fields):
    if not isinstance(raw_fields, list):
        return None, 0
    kept = [f for f in raw_fields if not is_invalid_custom_field(f)]
    return kept, len(raw_fields) - len(kept)


def _clean_autopilot_tasks(c, log) -> int:
    if not _table_exists(c, TABLE_TASK):
        log.info(f"202611240001 {TABLE_TASK} 不存在，跳过")
        return 0
    rows = c.execute(
        f"SELECT id, custom_fields FROM {TABLE_TASK} "
        "WHERE custom_fields IS NOT NULL AND custom_fields != ''").fetchall()
    changed = 0
    for task_id, raw in rows:
        try:
            fields = json.loads(raw or "[]")
        except Exception as e:
            log.warning(f"202611240001 task {task_id} custom_fields 无法解析，跳过: {e}")
            continue
        kept, dropped = _clean_fields(fields)
        if kept is None or not dropped:
            continue
        c.execute(
            f"UPDATE {TABLE_TASK} SET custom_fields=? WHERE id=?",
            (json.dumps(kept, ensure_ascii=False) if kept else "", task_id))
        changed += 1
    return changed


def _clean_scene_options(c, log) -> int:
    if not _table_exists(c, TABLE_SCENE):
        log.info(f"202611240001 {TABLE_SCENE} 不存在，跳过")
        return 0
    rows = c.execute(
        f"SELECT scene_id, repo_key, advanced_options FROM {TABLE_SCENE} "
        "WHERE advanced_options IS NOT NULL AND advanced_options != ''").fetchall()
    changed = 0
    for scene_id, repo_key, raw in rows:
        try:
            opts = json.loads(raw or "{}")
        except Exception as e:
            log.warning(f"202611240001 scene {scene_id} advanced_options 无法解析，跳过: {e}")
            continue
        if not isinstance(opts, dict):
            continue
        kept, dropped = _clean_fields(opts.get("custom_fields"))
        if kept is None or not dropped:
            continue
        opts["custom_fields"] = kept
        c.execute(
            f"UPDATE {TABLE_SCENE} SET advanced_options=? WHERE scene_id=? AND repo_key=?",
            (json.dumps(opts, ensure_ascii=False), scene_id, repo_key))
        changed += 1
    return changed


def cleanup_invalid_custom_fields(conn=None) -> None:
    from contextlib import nullcontext

    from src.kernel.config import log

    if conn is None:
        from src.kernel.session_manager import db, db_lock

        conn, lock = db, db_lock
    else:
        lock = nullcontext()
    with lock:
        c = conn.cursor()
        _tasks = _clean_autopilot_tasks(c, log)
        _scenes = _clean_scene_options(c, log)
        conn.commit()
    log.info(
        f"202611240001 存量 custom_fields 清理完成：autopilot_tasks {_tasks} 行、"
        f"devops_pipeline_scene {_scenes} 行")


def verify_custom_fields_clean(conn=None) -> None:
    from src.kernel.config import log

    if conn is None:
        from src.kernel.session_manager import db

        conn = db
    c = conn.cursor()
    residues = []
    if _table_exists(c, TABLE_TASK):
        for task_id, raw in c.execute(
                f"SELECT id, custom_fields FROM {TABLE_TASK} "
                "WHERE custom_fields IS NOT NULL AND custom_fields != ''").fetchall():
            try:
                fields = json.loads(raw or "[]")
            except Exception as e:
                log.debug(f"202611240001: unparsable task custom_fields kept (task#{task_id}): {e}")
                continue
            if isinstance(fields, list):
                bad = [f for f in fields if is_invalid_custom_field(f)]
                if bad:
                    residues.append(f"task#{task_id}")
    if _table_exists(c, TABLE_SCENE):
        for scene_id, raw in c.execute(
                f"SELECT scene_id, advanced_options FROM {TABLE_SCENE} "
                "WHERE advanced_options IS NOT NULL AND advanced_options != ''").fetchall():
            try:
                opts = json.loads(raw or "{}")
            except Exception as e:
                log.debug(f"202611240001: unparsable scene advanced_options kept (scene#{scene_id}): {e}")
                continue
            if not isinstance(opts, dict):
                continue
            bad = [f for f in (opts.get("custom_fields") or []) if is_invalid_custom_field(f)]
            if bad:
                residues.append(f"scene#{scene_id}")
    if residues:
        raise RuntimeError(
            "202611240001 post_check 未收敛：残留非法 custom_fields → "
            + ", ".join(residues) + "（不盖章，下次启动重试）")
    log.info("202611240001 post_check 通过：存量 custom_fields 无非法条目")


MIGRATION = {
    "version": "202611240001",
    "name": "autopilot-custom-fields-cleanup",
    "kind": "cleanup",
    "fn": cleanup_invalid_custom_fields,
    "domains": ("mgmt",),
    "post_check": verify_custom_fields_clean,
}
