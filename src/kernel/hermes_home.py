"""Platform-aware Hermes home resolution.

Grape runs as a worker on the host where Hermes is installed. On Windows the Hermes
installer commits its dependency environment under ``%LOCALAPPDATA%\\hermes`` while
``~/.hermes`` does not exist; resolving the default to ``~/.hermes`` builds an empty
ACP overlay home whose ``installs/<key>/facts.json`` is missing, so ``hermes.exe``
refuses to start with "no dependency environment is committed for this install".
"""

import os
import sys


def hermes_home(env=None) -> str:
    """Return the Hermes home for the current process or the given ``env`` mapping."""
    env = os.environ if env is None else env
    raw = str(env.get("HERMES_HOME") or "").strip()
    if raw:
        return os.path.expanduser(raw)
    suffix = str(env.get("HERMES_DATA_DIR_SUFFIX") or "")
    if sys.platform == "win32":
        local = str(env.get("LOCALAPPDATA") or "").strip()
        base = local if local else os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "hermes" + suffix)
    return os.path.join(os.path.expanduser("~"), ".hermes" + suffix)