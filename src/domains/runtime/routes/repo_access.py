"""仓库访问作用域校验（runtime 域路由共用，防 IDOR）。

从 `routes/tasks.py` 抽出（Issue #4362 QA Standards #5：runs 路由不应私有导入
tasks 的实现，避免 Feature Envy/循环依赖）。任务与 run 反查共用同一口径：

- 用户级（JWT / API Key）：repo_key 必须在该用户托管仓库（get_managed_repos）内；
- 会话 token（tk_）：repo_key 必须匹配 token 作用域（session_key 对应仓库）。
"""
from fastapi import HTTPException
from src.api.auth_caps import is_worker_session


def require_repo_access(user: dict, repo_key: str):
    """校验调用方可访问指定仓库；不满足抛 403（与 tasks 历史口径一致）。"""
    from src.kernel.repo_key import repo_key_casefold
    if is_worker_session(user):
        if not user.get("repo_key") or repo_key_casefold(user.get("repo_key")) != repo_key_casefold(repo_key):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该仓库任务（作用域不匹配）"})
        return
    from src.domains.mgmt import public as _user_db
    # MR !3138 A9：候选集由平台卡清单派生（同 src/api/deps.py check_repo_access 口径，
    # 大小写 + 托管前缀均不敏感，避免登记写法与前缀差异造成误拒/旁路）。
    from src.kernel.repo_key import to_repo_key, repo_key_candidates
    _cands = {repo_key_casefold(c) for c in repo_key_candidates(to_repo_key(repo_key))}
    _managed = {repo_key_casefold(r.get("repo_key")) for r in _user_db.get_managed_repos(user.get("id") or 0)}
    if not (_managed & _cands):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该仓库任务"})