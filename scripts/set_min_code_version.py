#!/usr/bin/env python3
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

_VERSION_SHAPE_RE = re.compile(r"^(g-)?\d{4}(\.\d{1,2}){1,2}([.-].*)?$|^fp-[0-9a-f]{6,}$")
_USAGE = "Usage: python3 scripts/set_min_code_version.py <target-version>"


def _validate_version(value: str) -> str:
    if not value:
        return "版本号为空"
    if not _VERSION_SHAPE_RE.match(value):
        return (f"版本号必须带数值点分前缀（如 2026.12.01 或 2026.12.01-rc1），"
                f"或是目标代码 current_code_version() 的 fp- 指纹原值；"
                f"与主控自身版本（g-2026.10.30-abc123）可比。收到: {value!r}")
    return ""


def main(argv):
    if len(argv) != 2:
        print(_USAGE)
        return 2
    value = argv[1].strip()
    reason = _validate_version(value)
    if reason:
        print(f"ERROR: {reason}")
        return 2
    from src.api.db_setup import init_database, set_min_code_version, get_min_code_version
    init_database()
    set_min_code_version(value)
    readback = get_min_code_version()
    if readback != value:
        print(f"ERROR: 回读不一致（写入 {value}，读回 {readback}）")
        return 1
    print(f"OK: meta.min_code_version = {readback}（cleanup 迁移门槛已生效；"
          f"自身版本 ≥ 该值的实例将放行 kind=cleanup 迁移）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))