from __future__ import annotations

import os

USER_BIN_DIRS = (
    "~/.local/bin",
    "~/.local/npm-global/bin",
    "~/.local/share/pnpm",
    "~/.npm-global/bin",
    "~/.opencode/bin",
)


def ensure_user_bin_dirs() -> list[str]:
    path = os.environ.get("PATH", "")
    parts = path.split(os.pathsep) if path else []

    added: list[str] = []
    for raw in USER_BIN_DIRS:
        directory = os.path.expanduser(raw)
        if os.path.isdir(directory) and directory not in parts:
            parts.insert(0, directory)
            added.append(directory)

    if added:
        os.environ["PATH"] = os.pathsep.join(parts)
    return added
