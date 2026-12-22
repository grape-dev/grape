"""三态 hook 查询的共享解析契约（Issue #7632 · 坏味道 CS1-14）。

四个平台 finder（GitCode v5 / GitHub / GitLab / generic 端口）此前各写一份
「非列表响应抛错、空列表=确认无、命中缺 id 抛错、有 hook 但无匹配返回 None」
的判定。口径一改就要同步改四处 —— #7632 复审出现的「空列表到底算不算确认无」
分歧正是这个重复结构长出来的。本模块把解析与校验收敛到一处，各平台只保留
「这家的 payload 里 URL 挂在哪」这一处差异。

三态契约（调用方不得把「无法判定」当成「确认不存在」去清凭据）：

- payload 不是列表        → 无法判定，抛 :class:`HookLookupUncertain`
- payload 是空列表        → 读到完整列表且确认无匹配，返回 ``None``
- 命中且带 id             → 返回 ``id``
- 命中但缺 id             → 无法判定，抛 :class:`HookLookupUncertain`
- 有 hook 但无匹配        → 返回 ``None``
"""

from __future__ import annotations

from typing import Callable

#: 缺省匹配器：payload 里的恒等 URL 字段（GitCode v5 / GitLab / 部分 generic 形态）。
URL_FIELD = "url"

#: GitHub 与部分 generic 形态把 URL 挂在 ``config.url`` 下。
CONFIG_URL_FIELD = "config.url"


class HookLookupUncertain(RuntimeError):
    """``find_webhook`` 无法判定上游是否存在同 URL hook。

    契约：返回 int = 命中；返回 None = 已读到完整 hooks 列表且确认无匹配
    （**空列表同样算确认无**，它是首次托管/删净后重托管的常态）；抛出本类或
    上游异常 = 无法判定（权限不足/非列表/网络失败/重试耗尽）。调用方不得把
    无法判定当成「确认不存在」去清凭据。
    """


def hook_url(hook: dict, field: str = URL_FIELD) -> str:
    """取 hook 条目里的 URL；``config.url`` 形态做一次嵌套解析。"""
    if not isinstance(hook, dict):
        return ""
    if field == CONFIG_URL_FIELD:
        cfg = hook.get("config")
        return str((cfg or {}).get("url") or "") if isinstance(cfg, dict) else ""
    return str(hook.get(field) or "")


def pick_hook_id(payload, matches: Callable[[dict], bool], *,
                 label: str, owner: str = "", repo: str = "") -> "int | None":
    """按三态契约解析一页 hooks 结果（见模块文档）。"""
    where = f"{owner}/{repo}" if (owner or repo) else ""
    if not isinstance(payload, list):
        raise HookLookupUncertain(f"{label}: unexpected hooks payload for {where}")
    if not payload:
        return None
    for hook in payload:
        if not isinstance(hook, dict):
            # Issue #7632 CS3-08（复审）：出现脏项即「无法判定」。跳过脏项继续扫会把
            # 「解析不了这一页」悄悄变成「确认上游没有 hook」，混合页里还可能漏掉真正
            # 的匹配项；两种结果都会让调用方走 missing 分支清掉本地 webhook_id。
            raise HookLookupUncertain(f"{label}: non-dict hook entry for {where}")
        if not matches(hook):
            continue
        hook_id = hook.get("id")
        if not hook_id:
            raise HookLookupUncertain(
                f"{label}: matched hook without id for {where}")
        return hook_id
    return None
