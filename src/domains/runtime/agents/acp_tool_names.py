
UNKNOWN_TOOL = "unknown"

EDIT_APPROVAL_TOOL = "edit-approval"
_EDIT_APPROVAL_CALL_ID_PREFIX = "edit-approval"

# 缓存容量上限：单任务内工具调用数远小于此值，超限按插入序淘汰最旧一条防无界增长
_CACHE_MAX = 4096


def tool_name_from_call_id(tool_call_id) -> str:
    key = str(tool_call_id or "").strip().lower()
    if key.startswith(_EDIT_APPROVAL_CALL_ID_PREFIX):
        return EDIT_APPROVAL_TOOL
    return ""


class ACPToolNameCache:

    def __init__(self, maxsize: int = _CACHE_MAX):
        self._maxsize = maxsize if maxsize and maxsize > 0 else _CACHE_MAX
        self._names: dict[str, str] = {}

    def remember(self, tool_call_id, tool_name) -> None:
        key = str(tool_call_id or "").strip()
        val = str(tool_name or "").strip()
        if not key or not val:
            return
        if key not in self._names and len(self._names) >= self._maxsize:
            self._names.pop(next(iter(self._names)), None)
        self._names[key] = val

    def lookup(self, tool_call_id) -> str:
        key = str(tool_call_id or "").strip()
        if not key:
            return ""
        return self._names.get(key, "")


def resolve_tool_name(cached: str, title, tool_call_id="") -> str:
    if cached:
        return cached
    parsed = _tool_name_from_title(title)
    if parsed:
        return parsed
    from_call_id = tool_name_from_call_id(tool_call_id)
    if from_call_id:
        return from_call_id
    if title and str(title).strip():
        return str(title)
    return UNKNOWN_TOOL


def _tool_name_from_title(title) -> str:
    if not title:
        return ""
    s = str(title).strip()
    if s.startswith("💻") or s.startswith("$ "):
        return "terminal"
    if s.startswith("✅"):
        return ""
    return s
