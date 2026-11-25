"""仓库托管校验（Issue #4246）。

未托管仓库在仓库级读接口上的口径必须一致：统一 403，并在错误体给出机器可识别
错误码 ``unhosted`` 与 ``host_required`` 引导，消除「project-info / settings 返回
200，dashboard / pipeline 返回 403」的分叉。

判定维度说明：本模块只判定「仓库是否已在 managed_repos 登记（全局托管）」，
「当前用户对该仓库是否有权访问」仍由调用方的鉴权 / 作用域 / user_repos 校验负责。
"""
from __future__ import annotations

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.db_lock_metrics import LockAcquireTimeout

UNHOSTED_CODE = "unhosted"


class UnhostedRepoError(HTTPException):
    """仓库未托管（仓库级读接口统一 403 + code=unhosted）。

    继承 HTTPException：即使自定义处理器未注册，也能按标准 403 返回；
    注册处理器后响应体继续走统一 detail 信封。
    """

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
        """标准错误体（与 Spec #4246 约定一致）。"""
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
    """托管判定的候选集：平台前缀候选 + 登记实际大小写候选（#3397 读取侧入口）。

    路由只拿到裸 owner/repo，且请求路径可能全小写；裸 ``to_repo_key`` 会按默认
    ``gitcode:`` 前缀派生、且与登记写法大小写不一致时漏查 → 已托管仓被误判未托管。
    候选集只负责「把可能命中的键都带上」；大小写不敏感的权威比对在
    ``managed_repo_exists_any_ci`` 的 ``LOWER(repo_key)`` 一次查询内完成。
    """
    from src.kernel.repo_key import repo_key_candidates_ci, to_repo_key
    return repo_key_candidates_ci(to_repo_key(repo_key))


def is_repo_hosted(owner: str, repo: str = "") -> bool:
    """仓库是否已托管（managed_repos 全局登记，大小写不敏感）。

    三态口径（Issue #4246 复审 R1/R3）：
    - 登记命中任一候选键 → True（与 ``resolve_repo_key_ci`` 同一大小写不敏感口径）；
    - 未登记 → False（调用方据此 403 ``unhosted``）；
    - **判定不出不落到未托管**：``LockAcquireTimeout`` 原样上抛（交 #4295 处理器
      返回 503 + Retry-After，本进程繁忙可重试），其它查询异常按「已托管」失败开放
      并告警，保持改动前「不新增 403」的读兼容。
    """
    if not repo and "/" in (owner or ""):
        owner, repo = owner.split("/", 1)
    repo_key = f"{owner}/{repo}" if repo else (owner or "")
    try:
        from src.domains.mgmt.user.db import managed_repo_exists_any_ci
        return bool(managed_repo_exists_any_ci(_hosting_candidates(repo_key)))
    except LockAcquireTimeout:
        raise  # 等锁超预算 ≠ 未托管：不得静默降级成 403 unhosted（#4295 语义分层）
    except Exception as e:  # noqa: BLE001 - 判定不出时保持旧行为（不新增 403）
        log.warning(f"is_repo_hosted: managed_repos probe failed for {repo_key}: {e}")
        return True


def ensure_repo_hosted(owner: str, repo: str = "") -> str:
    """未托管则抛 UnhostedRepoError；已托管返回裸 owner/repo。"""
    if not repo and "/" in (owner or ""):
        owner, repo = owner.split("/", 1)
    if not is_repo_hosted(owner, repo):
        raise UnhostedRepoError(owner, repo)
    return f"{owner}/{repo}"