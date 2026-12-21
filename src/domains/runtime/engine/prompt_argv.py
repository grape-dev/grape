"""prompt 进入 argv 时的位置归一。

CLI 的选项解析器把首字符为 '-' 的 token 当成选项：放在 `--` 之后按位置参数
处理，绑到选项值时用 `-o=PROMPT` 的显式赋值形式。opencode 的 prompt 不进
argv（stdin），不经过这里。
"""


def positional_prompt_args(prompt: str) -> list[str]:
    """位置参数位：'-' 开头时前置 `--` 结束选项解析。"""
    if not prompt:
        return []
    if prompt.startswith("-"):
        return ["--", prompt]
    return [prompt]


def option_value_args(flag: str, prompt: str) -> list[str]:
    """选项值位：'-' 开头时合成 `-o=PROMPT` 单 token，否则 `-o PROMPT`。"""
    if not prompt:
        return [flag]
    if prompt.startswith("-"):
        return [f"{flag}={prompt}"]
    return [flag, prompt]
