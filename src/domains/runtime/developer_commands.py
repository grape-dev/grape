"""开发者指令解析：评论/消息里由用户显式下达的 done / cancel / resume。

指令是用户对这单做出的决定，只能由用户显式表达。判定只认「整条文本就是指令」这一种
形状——一条消息里只要还带着别的内容，它就是在跟人说话，从中推断意图会替用户把单结掉、
把在跑的任务掐掉。解析与判定共用同一张表，避免两处口径漂移。
"""

_DEVELOPER_COMMANDS = {
    "/done": "done",
    "确认完成": "done",
    "任务完成": "done",
    "完成任务": "done",
    "/cancel": "cancel",
    "取消任务": "cancel",
    "/resume": "resume",
    "恢复任务": "resume",
}

_DEVELOPER_COMMAND_ACTIONS = {
    "done": "confirm_done",
    "cancel": "cancel_task",
    "resume": "resume_task",
}


def parse_developer_command(text: "str | None") -> str:
    """把整条消息解析成指令（done/cancel/resume），不是指令时返回空串。

    忽略大小写、首尾空白与句末标点；其余任何写法都不算命中。
    """
    normalized = str(text or "").strip().lower().rstrip("。.！!~～\n\t ")
    return _DEVELOPER_COMMANDS.get(normalized, "")


def command_action(command: str) -> str:
    """把指令名映射成动作名（confirm_done / cancel_task / resume_task）。

    动作名只此一份：issue 评论路径与会话 chat 路径按它分派，各自负责不同的副作用
    （前者记 skip 事件，后者回会话文案），新增指令先在这里登记再落到执行处。
    """
    return _DEVELOPER_COMMAND_ACTIONS.get(str(command or ""), "")
