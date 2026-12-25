

def positional_prompt_args(prompt: str) -> list[str]:
    if not prompt:
        return []
    if prompt.startswith("-"):
        return ["--", prompt]
    return [prompt]


def option_value_args(flag: str, prompt: str) -> list[str]:
    if not prompt:
        return [flag]
    if prompt.startswith("-"):
        return [f"{flag}={prompt}"]
    return [flag, prompt]
