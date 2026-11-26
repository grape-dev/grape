"""托管身份分词：仓库所有者令牌 与 bot 令牌的边界（回归修复）。

背景（2026-11-25 回归）：托管入口把「凭据解析器命中的令牌」直接当成仓库所有者
令牌使用。解析器固定顺序是 `仓库级 bot（rc）→ 全局 bot（global）→ 用户（user）`，
因此普通用户托管自己名下仓库时命中 `source=global`——那是全局 bot 的令牌：

- 用它去邀请 bot 自己（`PUT /collaborators/{bot}`）→ 上游 403/500；
- 降级「路径 B」时又复用它建 webhook → 同样 403；
- 外层 catch-all 把 403 折成 502「托管服务暂时不可用」，真因被掩盖。

本模块只做一件事：给定「用户令牌」与「解析器命中的来源/令牌」，选出可用于
**以仓库所有者身份**操作的令牌。bot 令牌永远不被认作所有者令牌。

对照参考实现：GitHub 分支一直用 `with_oauth_token(user, ...)` 做邀请，因此不受
该回归影响。
"""

# 解析器来源中，可作为「仓库所有者身份」使用的层：
# - user：命中的就是用户本人令牌；
# - rc：仓库级 bot 由用户显式绑定并在绑定接口校验过权限，属该仓库的授权身份
#       （GitHub 分支同样在 rc 时用绑定令牌做预检）。
# global 是平台级 bot，永远不会被认作所有者令牌——这正是本次回归的错源。
_OWNER_LAYER_SOURCES = ("user", "rc")


def resolve_owner_token(user_token: "str | None", cred_source: "str | None" = "",
                        cred_token: "str | None" = "") -> str:
    """选出「以仓库所有者身份」操作可用的令牌（邀请协作者 / 路径 B 建 webhook）。

    优先级：
    1. 用户在平台的显式令牌（OAuth / PAT，`user_token`）——托管预检用的同一个身份；
    2. 解析器命中「用户身份」层（`source=user`）或仓库级绑定 bot（`source=rc`，
       绑定接口已校验其仓库权限）时，其令牌可作为该仓库的授权身份；
    3. `global`（平台级 bot）一律不认——用全局 bot 令牌去邀请自己/建 hook 会被上游 403。

    返回空串表示「无法以所有者身份操作」，调用方按 `TOKEN_NOT_BOUND` 结构化失败
    （HTTP 400，避免 401 触发前端登出），**不得**回落使用 bot 令牌。

    Args:
        user_token: 用户在该平台的显式令牌（可能为空）。
        cred_source: 凭据解析器命中的来源（`rc` / `global` / `user` / 空）。
        cred_token: 解析器命中的令牌（仅在 `source=user` 时可用作所有者令牌）。
    """
    explicit = (user_token or "").strip()
    if explicit:
        return explicit
    if (cred_source or "").strip() in _OWNER_LAYER_SOURCES:
        return (cred_token or "").strip()
    return ""