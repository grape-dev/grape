from __future__ import annotations

from typing import Any


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    text = str(value)
    if text == "" or any(ch in text for ch in ":#{}[],&*?|-<>=!%@`\"'\n"):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return text


def _yaml_lines(key: str, value: Any, indent: int = 0) -> list[str]:
    pad = " " * indent
    if isinstance(value, list):
        if not value:
            return [f"{pad}{key}: []"]
        lines = [f"{pad}{key}:"]
        for item in value:
            if isinstance(item, dict):
                first = True
                for k, v in item.items():
                    if first:
                        lines.append(f"{pad}  - {k}: {_yaml_scalar(v)}")
                        first = False
                    else:
                        lines.append(f"{pad}    {k}: {_yaml_scalar(v)}")
            else:
                lines.append(f"{pad}  - {_yaml_scalar(item)}")
        return lines
    if isinstance(value, dict):
        if not value:
            return [f"{pad}{key}: {{}}"]
        lines = [f"{pad}{key}:"]
        for k, v in value.items():
            lines.extend(_yaml_lines(str(k), v, indent + 2))
        return lines
    return [f"{pad}{key}: {_yaml_scalar(value)}"]


def front_matter(fields: dict[str, Any]) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if value in (None, "", []):
            continue
        lines.extend(_yaml_lines(str(key), value))
    lines.append("---")
    return "\n".join(lines) + "\n"


def quote_lines(text: str) -> list[str]:
    lines = []
    for raw in str(text or "").splitlines():
        if raw.lstrip().startswith(">"):
            line = raw.lstrip()[1:]
            if line.startswith(" "):
                line = line[1:]
            lines.append(line.rstrip())
    return lines
