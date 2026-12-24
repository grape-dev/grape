
import os
import sys

_MIN_PYTHON = (3, 10)


def ensure_python_version(version_info=None, min_version=_MIN_PYTHON) -> None:
    vi = version_info if version_info is not None else sys.version_info
    if vi >= min_version:
        return
    cur = f"{vi[0]}.{vi[1]}.{vi[2]}" if len(vi) >= 3 else f"{vi[0]}.{vi[1]}"
    req = ".".join(str(x) for x in min_version)
    sys.stderr.write(
        f"[ERROR] Grape 主服务要求 Python >= {req}，当前为 {cur}\n"
        "请升级 Python 后重试（推荐 3.12）。详见 docs/0-to-1-checklist.md 环境阶段。\n"
    )
    sys.exit(1)
