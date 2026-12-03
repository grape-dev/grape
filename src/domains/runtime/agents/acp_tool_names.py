"""ACP 适配器公共工具名缓存与解析（Issue #3819）。

三个 ACP 适配器（hermes_acp / aishell_acp / hwcloud_acp）对 tool_call_update
的取名口径统一（沙箱 acp_wrapper.py 为独立脚本，内联同口径实现）：

- tool_call 时按 toolCallId 记住工具名（remember，含 #976 的 unknown 占位）；
- tool_call_update 常只带 toolCallId + status（失败/超时场景不带 title/name），
  取名优先级：缓存 → title 解析 → title 原文 → unknown（与 #976 口径一致），
  杜绝 "Tool  failed" 双空格空名事件。

缓存挂在执行实例（client 每次执行新建）上，实例销毁即清理，不会跨任务串名。
本模块不 import 任何 src 模块（check-arch R5：不新增模块级环）。
"""

UNKNOWN_TOOL = "unknown"

# 缓存容量上限：单任务内工具调用数远小于此值，超限按插入序淘汰最旧一条防无界增长
_CACHE_MAX = 4096


class ACPToolNameCache:
    """执行实例作用域的 toolCallId → tool_name 映射。"""

    def __init__(self, maxsize: int = _CACHE_MAX):
        self._maxsize = maxsize if maxsize and maxsize > 0 else _CACHE_MAX
        self._names: dict[str, str] = {}

    def remember(self, tool_call_id, tool_name) -> None:
        """tool_call 时记录工具名；id 或名为空不记。"""
        key = str(tool_call_id or "").strip()
        val = str(tool_name or "").strip()
        if not key or not val:
            return
        if key not in self._names and len(self._names) >= self._maxsize:
            self._names.pop(next(iter(self._names)), None)
        self._names[key] = val

    def lookup(self, tool_call_id) -> str:
        """按 toolCallId 查缓存；未命中/空 id 返回空串。"""
        key = str(tool_call_id or "").strip()
        if not key:
            return ""
        return self._names.get(key, "")


def resolve_tool_name(cached: str, title) -> str:
    """tool_call_update 取名优先级：缓存 → title 解析 → title 原文 → unknown。"""
    if cached:
        return cached
    parsed = _tool_name_from_title(title)
    if parsed:
        return parsed
    if title and str(title).strip():
        return str(title)
    return UNKNOWN_TOOL


def _tool_name_from_title(title) -> str:
    """从 ACP tool title 解析工具名（由各适配器迁入，唯一实现）。

    title 格式："terminal" / "write_file" 等直接名，或 "💻 $ command" /
    "✅ Tool N" 等装饰文案（💻 → terminal，✅ → 解析不出，交由上层兜底）。
    """
    if not title:
        return ""
    s = str(title).strip()
    if s.startswith("💻") or s.startswith("$ "):
        return "terminal"
    if s.startswith("✅"):
        return ""
    return s
