
from __future__ import annotations

import os

import shutil

from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import repos as _repos

class RepoMigrateError(Exception):
    pass


def _normalize_keys(repo_key: str) -> list[str]:
    if not repo_key:
        return []
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    base = f"{owner}/{repo}" if owner and repo else repo_key
    keys = [repo_key, f"{provider}:{base}", base]
    return list(dict.fromkeys(k for k in keys if k))

def migrate_repo_key(repo_key: str, new_owner: str, new_repo: str,
                     operator_id: int = 0) -> dict:
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    provider, old_owner, old_repo = parse_repo_key(repo_key)
    repo_key = to_repo_key(repo_key)
    new = f"{provider}:{new_owner}/{new_repo}" if provider else f"{new_owner}/{new_repo}"
    stats = {"tables": 0, "dirs_moved": 0, "repo_key": new}

    if not repo_key or not new_owner or not new_repo:
        return stats
    if new == repo_key:
        return stats

    old_keys = _normalize_keys(repo_key)

    try:
        _mg_stats = _repos.migrate_repo_key_mgmt(repo_key, old_keys, new, new_owner, new_repo)
    except Exception as e:
        log.warning(f"Migrate repo_key mgmt segment failed (rolled back) {repo_key}->{new}: {e}")
        _audit(repo_key, new, operator_id, {"error": str(e), "rolled_back": True, "segment": "mgmt"})
        raise RepoMigrateError(f"migrate repo_key failed at mgmt segment: {e}") from e
    try:
        _rt_stats = _repos.migrate_repo_key_runtime(old_keys, new)
    except Exception as e:
        log.warning(f"Migrate repo_key runtime segment failed after mgmt committed "
                    f"{repo_key}->{new}: {e}")
        _audit(repo_key, new, operator_id,
               {"error": str(e), "mgmt_committed": True, "segment": "runtime"})
        raise RepoMigrateError(f"migrate repo_key failed at runtime segment: {e}") from e
    stats["tables"] = sum(_mg_stats.values()) + sum(_rt_stats.values())
    stats["by_table"] = {**_mg_stats, **_rt_stats}

    stats["dirs_moved"] = _migrate_workspace_dir(repo_key, new)

    log.info(f"Migrate repo_key {repo_key}->{new} done: {stats}")
    _audit(repo_key, new, operator_id, stats)
    return stats

def _migrate_workspace_dir(old: str, new: str) -> int:
    from src.kernel.repo_key import workspace_repo_dir
    old_dir = workspace_repo_dir(old)
    new_dir = workspace_repo_dir(new)
    if not os.path.isdir(old_dir):
        return 0
    if os.path.isdir(new_dir):
        try:
            for name in os.listdir(old_dir):
                src_path = os.path.join(old_dir, name)
                dst_path = os.path.join(new_dir, name)
                if os.path.exists(dst_path):
                    continue
                shutil.move(src_path, dst_path)
            shutil.rmtree(old_dir, ignore_errors=True)
            return 1
        except Exception as e:
            log.warning(f"Migrate workspace dir merge failed ({old_dir}->{new_dir}): {e}")
            return 0
    try:
        os.makedirs(os.path.dirname(new_dir), exist_ok=True)
        shutil.move(old_dir, new_dir)
        return 1
    except Exception as e:
        log.warning(f"Migrate workspace dir move failed ({old_dir}->{new_dir}): {e}")
        return 0

def _audit(old: str, new: str, operator_id: int, detail: dict) -> None:
    try:
        _accounts.log_audit(
            "repo_migrate",
            user_id=operator_id,
            detail={"old_repo_key": old, "new_repo_key": new, **detail},
        )
    except Exception as e:
        log.warning(f"Migrate audit failed: {e}")
