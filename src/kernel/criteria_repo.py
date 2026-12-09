"""受控判据仓（criteria repo）白名单：技能自进化 git 写通道的目标仓登记（Issue #5980）。

背景
----
`grape git` 的凭据注入端点历史上只接受会话级临时 token（tk_/tko_）。tk_ 与**任务仓**
绑定（`scene_policy.GIT_CREDENTIAL` 要求同仓），而技能自进化要写的是**独立判据仓**
（例如 `And-ZJ2/my-grape-skills`）——既不是任务仓，也不能靠会话作用域表达。于是
用户级 API Key 必然 403，自进化建议落不了库。

本模块只回答「哪个仓被登记为受控判据仓」这一个事实，不回答「谁能写」（能力位在
`src/api/auth_caps.py`，ADR-2 单一事实源）。两者在端点侧一与一与，才放行。

配置
----
`GRAPE_CRITERIA_REPOS`：逗号 / 空白 / 换行分隔的 repo_key 列表。每一项：

- 带 provider 前缀：`gitcode:And-ZJ2/my-grape-skills`（推荐，跨平台歧义最小）；
- 无前缀 `owner/repo`：按 `gitcode` 解释（与 `repo_key.to_repo_key` 既有约定一致）。

设计约束
--------
- **fail-closed**：未配置 = 空名单 = 一律拒绝；解析失败的项直接丢弃并告警。
- **不支持通配符**：`*`、`owner/*` 一律忽略。判据仓是长期凭据的写目标，越权面必须
  逐仓登记（Spec「越权面控制 = 名单 + 审计」），不做隐式批量放行。
- 每次调用现读环境变量（不缓存）：测试可 monkeypatch，运维改名单无需重启进程。
"""

from __future__ import annotations

import os

from src.kernel.repo_key import same_repo_key

#: 受控判据仓名单的配置键（服务端环境变量，部署侧维护）。
ENV_CRITERIA_REPOS = "GRAPE_CRITERIA_REPOS"

#: 无前缀条目的默认 provider（与 `to_repo_key` 的历史约定一致）。
_DEFAULT_PROVIDER = "gitcode"


def _normalize_entry(raw: str) -> str:
    """单条名单项 → `provider:owner/repo`；不合法返回空串。

    provider 小写归一（`GITCODE:` 与 `gitcode:` 等价）；含通配符/段数不足一律拒绝。
    """
    item = str(raw or "").strip()
    if not item:
        return ""
    if "*" in item:
        # 通配符不做支持：要么逐仓登记，要么不放行（fail-closed）。
        return ""
    provider, sep, owner_repo = item.partition(":")
    if not sep:
        provider, owner_repo = _DEFAULT_PROVIDER, item
    provider = provider.strip().lower()
    owner_repo = owner_repo.strip().strip("/")
    parts = [p for p in owner_repo.split("/") if p]
    if not provider or len(parts) < 2:
        return ""
    return f"{provider}:{'/'.join(parts)}"


def criteria_repo_entries() -> tuple[str, ...]:
    """当前登记的受控判据仓（canonical repo_key，按原文顺序去重）。

    空名单（未配置 / 全部非法）= `()`，调用方据此 fail-closed。
    """
    raw = os.environ.get(ENV_CRITERIA_REPOS) or ""
    entries: list[str] = []
    for chunk in raw.replace("\n", ",").split(","):
        # 兼容空格分隔的多仓写法：`a/b c/d`
        for token in chunk.split():
            key = _normalize_entry(token)
            if key and key not in entries:
                entries.append(key)
    return tuple(entries)


def is_criteria_repo(repo_key: str) -> bool:
    """目标仓是否登记为受控判据仓（大小写 / provider 前缀归一比较）。"""
    target = str(repo_key or "").strip()
    if not target:
        return False
    return any(same_repo_key(target, key) for key in criteria_repo_entries())


def providers_for_bare_repo(owner_repo: str) -> tuple[str, ...]:
    """无前缀 `owner/repo` 在名单里登记过的全部 provider（去重、排序）。

    「无匹配」= `()`；「多平台重名」= 长度 > 1。调用方必须能区分这两种情况：
    重名时按默认平台回落会把 A 平台凭据下发/注入到 B 平台远端（Issue #5980
    QA Required），所以歧义必须显式 403 而不是当作「无覆盖」。
    """
    bare = "/".join([p for p in str(owner_repo or "").strip().strip("/").split("/") if p][:2])
    if not bare or "/" not in bare:
        return ()
    providers = set()
    for key in criteria_repo_entries():
        provider, _, registered = key.partition(":")
        if registered.casefold() == bare.casefold():
            providers.add(provider)
    return tuple(sorted(providers))


def provider_for_bare_repo(owner_repo: str) -> str:
    """无前缀 `owner/repo` 在名单里唯一所属的 provider；无 / 多平台重名返回空串。

    供 `/api/repos/{owner}/{repo}/git-credential` 解析 provider：用户级 API Key 没有
    会话 repo_key 可回退 provider，GitHub 上的判据仓（`github:o/r`）必须能按名单
    反解平台，否则会被默认的 gitcode 误判。重名（gitcode:o/r 与 github:o/r 同时登记）
    时返回空串——**端点不得把它当作「无覆盖」回落默认平台**，须改用
    `providers_for_bare_repo()` 判歧义并显式拒绝，让调用方走 provider 前缀。
    """
    providers = providers_for_bare_repo(owner_repo)
    return providers[0] if len(providers) == 1 else ""


__all__ = [
    "ENV_CRITERIA_REPOS",
    "criteria_repo_entries",
    "is_criteria_repo",
    "provider_for_bare_repo",
    "providers_for_bare_repo",
]