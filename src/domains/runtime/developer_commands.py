"""开发者指令解析：评论/消息里由用户显式下达的 done / cancel / resume。"""

import re

_DEVELOPER_COMMANDS = {
    "/done": "done",
    "/cancel": "cancel",
    "/resume": "resume",
}

_DEVELOPER_COMMAND_ACTIONS = {
    "done": "confirm_done",
    "cancel": "cancel_task",
    "resume": "resume_task",
}

_REPORT_TITLE_MARKERS = ("[晨会]", "[纪要]")
_REPORT_FIRST_LINE_RE = re.compile(r"^纪要\s*[:：]")


def _normalize_command_line(line: "str") -> str:
    return str(line or "").strip().lower().rstrip("。.！!~～ \t")


def parse_developer_command(text: "str | None", *,
                            bot_usernames: "list[str] | tuple[str, ...] | set[str] | None" = None,
                            require_mention: bool = False) -> str:
    mentions = {f"@{str(u).strip().lower()}" for u in (bot_usernames or ()) if str(u).strip()}
    for line in str(text or "").splitlines():
        normalized = _normalize_command_line(line)
        if not require_mention:
            command = _DEVELOPER_COMMANDS.get(normalized, "")
            if command:
                return command
        tokens = normalized.split()
        if len(tokens) == 2 and tokens[0] in mentions:
            command = _DEVELOPER_COMMANDS.get(tokens[1], "")
            if command:
                return command
    return ""


def is_report_comment(text: "str | None", issue_title: "str | None" = "") -> bool:
    """汇报/纪要类评论不参与指令解析。

    标题标记来自 Issue 台账（调用方先取标题），正文首行「纪要：」由作者显式声明。
    两类正文都是状态罗列，不携带操作者意图，应交由普通事件派发。
    """
    if any(marker in str(issue_title or "") for marker in _REPORT_TITLE_MARKERS):
        return True
    lines = str(text or "").splitlines()
    first_line = lines[0] if lines else ""
    return bool(_REPORT_FIRST_LINE_RE.match(first_line.strip()))


def command_action(command: str) -> str:
    """把指令名映射成动作名（confirm_done / cancel_task / resume_task）。

    动作名只此一份：issue 评论路径与会话 chat 路径按它分派，各自负责不同的副作用
    （前者记 skip 事件，后者回会话文案），新增指令先在这里登记再落到执行处。
    """
    return _DEVELOPER_COMMAND_ACTIONS.get(str(command or ""), "")
