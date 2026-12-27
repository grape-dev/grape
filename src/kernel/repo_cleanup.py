from __future__ import annotations

import os
import re
import shutil

from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import pipeline as _pipeline
from src.kernel.ports import repos as _repos


class RepoCleanupError(Exception):
    pass


_REPO_KEY_TABLES = (
    "issue",
    "issue_state",
    "issue_agent_session",
    "events",
    "event_skipped",
    "event_thread",
    "event_route_config",
    "agent_tasks",
    "agent_shared_knowledge",
    "devops_pipeline_scene",
    "chat_conversations",
    "chat_agent_session",
    "devops_agent_session",
    "repo_im_group_binding",
    "pipeline_instances",
    "grape_t_repo_credentials",
)


def _normalize_keys(repo_key: str) -> list[str]:
    if not repo_key:
        return []
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    base = f"{owner}/{repo}" if owner and repo else repo_key
    keys = [repo_key, f"{provider}:{base}", base]
    return list(dict.fromkeys(k for k in keys if k))


def _existing_tables(c) -> set[str]:
    try:
        rows = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r[0] for r in rows}
    except Exception:
        try:
            rows = c.execute("SHOW TABLES").fetchall()
            return {list(r)[-1] for r in rows}
        except Exception:
            return set()


def cascade_cleanup_repo_data(repo_key: str, owner: str, repo: str,
                              trigger: str = "platform",
                              operator_id: int = 0,
                              dry_run: bool = False) -> dict:
    keys = _normalize_keys(repo_key)
    stats = {"tables": 0, "skill_dirs": 0, "workspace_dirs": 0,
             "dry_run": bool(dry_run), "trigger": trigger}
    if not keys:
        return stats

    if owner and repo and not (re.match(r'^[\w.\-]+$', owner) and re.match(r'^[\w.\-]+$', repo)):
        log.warning(f"Cleanup skipped: invalid owner/repo {owner}/{repo}")
        return stats

    try:
        _rt_stats = _pipeline.purge_repo_rows(keys, dry_run=bool(dry_run))
    except Exception as e:
        log.warning(f"Cascade cleanup runtime segment failed (rolled back) {repo_key}: {e}")
        _audit(repo_key, trigger, operator_id, {"error": str(e), "rolled_back": True, "segment": "runtime"})
        raise RepoCleanupError(f"cascade cleanup failed: {e}") from e
    try:
        _mg_stats = _repos.purge_repo_rows(keys, dry_run=bool(dry_run))
    except Exception as e:
        log.warning(f"Cascade cleanup mgmt segment failed after runtime committed {repo_key}: {e}")
        _audit(repo_key, trigger, operator_id,
               {"error": str(e), "runtime_committed": True, "segment": "mgmt"})
        raise RepoCleanupError(f"cascade cleanup failed at mgmt segment: {e}") from e
    try:
        _cred_stats = _repos.purge_repo_credentials(keys, dry_run=bool(dry_run))
    except Exception as e:
        log.warning(f"Cascade cleanup credential segment failed {repo_key}: {e}")
        _audit(repo_key, trigger, operator_id,
               {"error": str(e), "segment": "credentials"})
        raise RepoCleanupError(f"cascade cleanup failed at credential segment: {e}") from e
    _rt_stats = dict(_rt_stats)
    _mg_stats = {**_mg_stats, **_cred_stats}
    stats["tables"] = sum(_rt_stats.values()) + sum(_mg_stats.values())
    stats["by_table"] = {**_rt_stats, **_mg_stats}

    if not dry_run:
        _cleanup_files(keys, owner, repo, stats)

    log.info(f"Cascade cleanup {repo_key} (trigger={trigger}): {stats}")
    _audit(repo_key, trigger, operator_id, stats)
    return stats


def _audit(repo_key: str, trigger: str, operator_id: int, detail: dict) -> None:
    try:
        _accounts.log_audit(
            "repo_cascade_cleanup",
            user_id=operator_id,
            detail={"repo_key": repo_key, "trigger": trigger, **detail},
        )
    except Exception as e:
        log.warning(f"Cascade cleanup audit failed: {e}")


def _cleanup_files(keys: list[str], owner: str, repo: str, stats: dict) -> None:
    from src.kernel.session_manager import db, db_lock

    def _mark_pending(k: str, on: bool):
        try:
            _key = f"cleanup_pending:{k}"
            if on:
                _pipeline.meta_set(_key, "1")
            else:
                _pipeline.meta_delete_keys([_key])
        except Exception as e:
            log.warning(f"Cleanup pending mark failed ({k}): {e}")

    try:
        _repo_skills_base = os.path.join(os.path.dirname(_repos.SKILL_DIR), "repo")
        for k in keys:
            _dir = os.path.join(_repo_skills_base, k)
            if os.path.isdir(_dir):
                _mark_pending(k, True)
                try:
                    shutil.rmtree(_dir)
                    stats["skill_dirs"] += 1
                    _mark_pending(k, False)
                except Exception as e:
                    log.warning(f"Cleanup skill dir failed ({k}): {e}")
    except Exception as e:
        log.warning(f"Cleanup skill dir failed: {e}")

    if not (owner and repo):
        return

    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import parse_repo_key, workspace_repo_dir
        _ws_base = WORKSPACE_DIR
        _provider, _, _ = parse_repo_key(keys[0]) if keys else ("gitcode", "", "")
        _provider = _provider or "gitcode"
        candidates = [
            workspace_repo_dir(keys[0]) if keys else "",
            os.path.join(_ws_base, owner, repo),
            os.path.join(_ws_base, repo),
            os.path.join(_ws_base, "feishu", f"{owner}_{repo}"),
            os.path.join(_ws_base, "vod", f"{owner}_{repo}"),
            os.path.join(_ws_base, "vod", _provider, f"{owner}_{repo}"),
            os.path.join(_ws_base, "history", owner, repo),
            os.path.join(_ws_base, "history", f"gitcode:{owner}", repo),
            os.path.join(_ws_base, "history", owner, _provider, f"{owner}_{repo}"),
        ]
        _pending_key = keys[0]
        _pending_on = False
        for _dir in candidates:
            _abs = os.path.normpath(_dir)
            if os.path.isdir(_abs) and _abs.startswith(os.path.normpath(_ws_base) + os.sep):
                if not _pending_on:
                    _mark_pending(_pending_key, True)
                    _pending_on = True
                try:
                    shutil.rmtree(_abs)
                    stats["workspace_dirs"] += 1
                except Exception as e:
                    log.warning(f"Cleanup workspace dir failed ({_abs}): {e}")
        if _pending_on:
            _still = any(os.path.isdir(os.path.normpath(d)) for d in candidates
                         if os.path.normpath(d).startswith(os.path.normpath(_ws_base) + os.sep))
            _mark_pending(_pending_key, bool(_still))
    except Exception as e:
        log.warning(f"Cleanup workspace dir failed: {e}")


def retry_pending_file_cleanups() -> int:
    pending = []
    try:
        pending = _pipeline.meta_keys_like("cleanup_pending:")
    except Exception as e:
        log.warning(f"Retry pending cleanups: read meta failed: {e}")
        return -1

    from src.kernel.config import WORKSPACE_DIR
    from src.kernel.repo_key import parse_repo_key, split_owner_repo, workspace_repo_dir
    _repo_skills_base = os.path.join(os.path.dirname(_repos.SKILL_DIR), "repo")

    remaining = 0
    for key in pending:
        rk = key[len("cleanup_pending:"):]
        provider, owner, repo_name = parse_repo_key(rk)
        if not (owner and repo_name):
            owner, repo_name = split_owner_repo(rk)
        done = True
        _dir = os.path.join(_repo_skills_base, rk)
        if os.path.isdir(_dir):
            try:
                shutil.rmtree(_dir)
            except Exception:
                done = False
        if owner and repo_name:
            for cand in (workspace_repo_dir(rk),
                         os.path.join(WORKSPACE_DIR, owner, repo_name),
                         os.path.join(WORKSPACE_DIR, repo_name)):
                _abs = os.path.normpath(cand)
                if os.path.isdir(_abs) and _abs.startswith(os.path.normpath(WORKSPACE_DIR) + os.sep):
                    try:
                        shutil.rmtree(_abs)
                    except Exception:
                        done = False
        if done:
            try:
                _pipeline.meta_delete_keys([key])
            except Exception:
                pass
        else:
            remaining += 1
    return remaining
