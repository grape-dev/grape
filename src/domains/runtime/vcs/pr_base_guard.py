"""PR base gate against the owning scene's work_branch (Issue #7714).

Worker-session PR creation must target the baseline of the task's bound scene
(snapshot, then repository default, then recommend fallback). User-initiated PRs,
sessions without a resolvable task issue and explicit release overrides pass.
"""
from __future__ import annotations

from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

ERROR_CODE = "PR_BASE_WORK_BRANCH_MISMATCH"


def resolve_expected_base(repo_key: str, user: dict | None) -> tuple[str, int | None]:
    """Return (scene work_branch, task issue number) for this session."""
    from src.domains.runtime.vcs.release_guard import resolve_session_task_issue
    from src.api.session_store import get_scene_work_branch
    from src.domains.mgmt import public as mgmt_public

    task_issue = resolve_session_task_issue(user or {})
    if not task_issue:
        return "", None
    expected = ""
    scene_id = ""
    try:
        from src.api.session_store import get_issue_scene
        scene_id = str(
            (get_issue_scene(repo_key, f"#{task_issue}") or ("", 0))[0] or ""
        ).strip()
    except Exception as e:
        log.warning(f"pr base guard: issue scene lookup failed "
                    f"repo={repo_key} issue=#{task_issue}: {e}")
    if scene_id:
        expected = str(
            get_scene_work_branch(repo_key, scene_id=scene_id) or "").strip()
    if not expected:
        try:
            repo_scene = str(mgmt_public.get_repo_scene(repo_key) or "").strip()
        except Exception as e:
            log.warning(f"pr base guard: repo default scene read failed "
                        f"repo={repo_key}: {e}")
            repo_scene = ""
        if repo_scene:
            expected = str(
                get_scene_work_branch(repo_key, scene_id=repo_scene) or "").strip()
    if not expected:
        try:
            fallback = str(
                (mgmt_public.scene_recommend_config(repo_key) or {})
                .get("fallback_scene") or "").strip()
        except Exception as e:
            log.warning(f"pr base guard: recommend fallback read failed "
                        f"repo={repo_key}: {e}")
            fallback = ""
        if fallback:
            expected = str(
                get_scene_work_branch(repo_key, scene_id=fallback) or "").strip()
    return expected, task_issue


def check_pr_base(repo_key: str, base: str, user: dict | None,
                  allow_base_override: bool = False) -> dict:
    """Validate PR base against the task scene work_branch.

    Returns {"ok": bool, "expected_base": str, "actual_base": str,
    "task_issue": int|None, "error_code": str}.
    """
    from src.api.auth_caps import is_worker_session
    actual = str(base or "").strip()
    out = {"ok": True, "expected_base": "", "actual_base": actual,
           "task_issue": None, "error_code": ""}
    if not is_worker_session(user):
        return out
    expected, task_issue = resolve_expected_base(repo_key, user)
    out["expected_base"] = expected
    out["task_issue"] = task_issue
    if not task_issue or not expected:
        return out
    # A13: trace + profile for PR base guard check
    with feature_span("pr_base_guard.check", {"repo_key": str(repo_key)[:60]}), \
         feature_profile({"feature": "pr_base_guard", "operation": "check"}):
        if allow_base_override:
            log.info(f"pr base guard overridden: repo={repo_key} base={actual or '-'} "
                     f"expected={expected} task_issue={task_issue}")
            return out
        if actual != expected:
            out["ok"] = False
            out["error_code"] = ERROR_CODE
            log.warning(
                f"pr base guard rejected: repo={repo_key} base={actual or '-'} "
                f"expected={expected} task_issue={task_issue or '-'} "
                f"session_key={(user or {}).get('session_key') or '-'}")
            try:
                from src.kernel.runtime_obs_metrics import record_pr_base_rejected
                record_pr_base_rejected(repo_key)
            except Exception:  # noqa: BLE001 - metric failure must not block guard
                pass
    return out
