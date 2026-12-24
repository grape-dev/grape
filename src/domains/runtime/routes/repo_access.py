from fastapi import HTTPException
from src.api.auth_caps import is_worker_session


def require_repo_access(user: dict, repo_key: str):
    from src.kernel.repo_key import repo_key_casefold
    if is_worker_session(user):
        if not user.get("repo_key") or repo_key_casefold(user.get("repo_key")) != repo_key_casefold(repo_key):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该仓库任务（作用域不匹配）"})
        return
    from src.domains.mgmt import public as _user_db
    from src.kernel.repo_key import to_repo_key, repo_key_candidates
    _cands = {repo_key_casefold(c) for c in repo_key_candidates(to_repo_key(repo_key))}
    _managed = {repo_key_casefold(r.get("repo_key")) for r in _user_db.get_managed_repos(user.get("id") or 0)}
    if not (_managed & _cands):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该仓库任务"})
