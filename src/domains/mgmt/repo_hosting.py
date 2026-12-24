from __future__ import annotations

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.db_lock_metrics import LockAcquireTimeout

UNHOSTED_CODE = "unhosted"


class UnhostedRepoError(HTTPException):

    def __init__(self, owner: str = "", repo: str = "", repo_key: str = ""):
        if not repo and "/" in (owner or ""):
            owner, repo = owner.split("/", 1)
        if not owner and repo_key:
            owner_repo = repo_key.split(":", 1)[-1]
            owner, _, repo = owner_repo.partition("/")
        self.owner = owner
        self.repo = repo
        self.repo_key = f"{owner}/{repo}"
        super().__init__(status_code=403, detail=self.as_body())

    def as_body(self) -> dict:
        return {
            "code": UNHOSTED_CODE,
            "message": (
                f"Repository {self.repo_key} is not hosted; "
                "host it before reading repository-scoped data"
            ),
            "repo": self.repo_key,
            "host_required": True,
        }


def _hosting_candidates(repo_key: str) -> "list[str]":
    from src.kernel.repo_key import repo_key_candidates_ci, to_repo_key
    return repo_key_candidates_ci(to_repo_key(repo_key))


def is_repo_hosted(owner: str, repo: str = "") -> bool:
    if not repo and "/" in (owner or ""):
        owner, repo = owner.split("/", 1)
    repo_key = f"{owner}/{repo}" if repo else (owner or "")
    try:
        from src.domains.mgmt.user.db import managed_repo_exists_any_ci
        return bool(managed_repo_exists_any_ci(_hosting_candidates(repo_key)))
    except LockAcquireTimeout:
        raise
    except Exception as e:
        log.warning(f"is_repo_hosted: managed_repos probe failed for {repo_key}: {e}")
        return True


def ensure_repo_hosted(owner: str, repo: str = "") -> str:
    if not repo and "/" in (owner or ""):
        owner, repo = owner.split("/", 1)
    if not is_repo_hosted(owner, repo):
        raise UnhostedRepoError(owner, repo)
    return f"{owner}/{repo}"
