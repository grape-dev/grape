

class TaskBlocked(Exception):
    pass


class CommandBlocked(Exception):
    """Command/tool execution denial with a structured source kind.

    ``kind`` is ``command_guard`` for dangerous-command rejections and
    ``prompt_injection`` for input-policy rejections routed through this
    exception, so callers do not classify by human-readable message prefix.
    """

    def __init__(self, message: str = "", *, kind: str = "command_guard"):
        super().__init__(message)
        self.kind = kind
