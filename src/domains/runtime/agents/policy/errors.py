

class TaskBlocked(Exception):
    pass


class CommandBlocked(Exception):

    def __init__(self, message: str = "", *, kind: str = "command_guard"):
        super().__init__(message)
        self.kind = kind
