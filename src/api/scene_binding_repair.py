import time

from src.kernel.config import log


def _resolve_repo_copy(scene_value: str, repo_key: str) -> str:
    from src.domains.mgmt.pipeline_config import scene_exists_in_repo
    if scene_exists_in_repo(scene_value, repo_key):
        return ""
    from src.domains.mgmt import public as mgmt_public
    try:
        market_id = mgmt_public.scene_active_official_id_by_name_any(scene_value)
    except Exception as _e:
        log.warning(f"repair_scene_bindings: market lookup failed: {_e}")
        return ""
    if not market_id:
        return ""
    try:
        return mgmt_public.scene_copy_id_by_market_any(market_id, repo_key)
    except Exception as _e:
        log.warning(f"repair_scene_bindings: copy lookup failed: {_e}")
        return ""


def repair_scene_bindings() -> dict:
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime import public as runtime_public
    repos_fixed = 0
    issues_fixed = 0
    repos_scanned = 0
    issues_scanned = 0
    started = time.time()

    try:
        repo_rows = mgmt_public.repo_bound_scene_rows_any()
        repos_scanned = len(repo_rows)
        for repo_key, dev_scene in repo_rows:
            copy_id = _resolve_repo_copy(dev_scene or "", repo_key)
            if not copy_id:
                continue
            if mgmt_public.set_repo_dev_scene_cas_any(repo_key, dev_scene, copy_id):
                repos_fixed += 1
                log.info(f"repair_scene_bindings: repo {repo_key} dev_scene "
                         f"'{dev_scene}' -> '{copy_id}' (Issue #541)")
    except Exception as e:
        log.warning(f"repair_scene_bindings: managed_repos scan failed: {e}")

    try:
        issue_rows = runtime_public.issue_bound_scene_rows_any()
        issues_scanned = len(issue_rows)
        for row_id, repo_key, issue_number, scene_id in issue_rows:
            copy_id = _resolve_repo_copy(scene_id or "", repo_key)
            if not copy_id:
                continue
            if runtime_public.set_issue_scene_cas_any(row_id, scene_id, copy_id):
                issues_fixed += 1
                log.info(f"repair_scene_bindings: issue {repo_key} #{issue_number} "
                         f"scene '{scene_id}' -> '{copy_id}' (Issue #541)")
    except Exception as e:
        log.warning(f"repair_scene_bindings: issue scan failed: {e}")

    if repos_fixed or issues_fixed:
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache
            invalidate_scene_cache("", "")
        except Exception as _e:
            log.warning(f"repair_scene_bindings: cache invalidate failed: {_e}")

    log.info(f"repair_scene_bindings: scanned {repos_scanned} repos / {issues_scanned} issues, "
             f"fixed {repos_fixed} repos / {issues_fixed} issues "
             f"in {time.time() - started:.2f}s (Issue #541)")
    return {"repos_fixed": repos_fixed, "issues_fixed": issues_fixed,
            "repos_scanned": repos_scanned, "issues_scanned": issues_scanned}
