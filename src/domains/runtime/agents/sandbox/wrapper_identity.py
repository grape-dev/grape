from __future__ import annotations

import hashlib

IDENTITY_EVENT = "wrapper_start"

DIGEST_WIDTH = 12


def _digest(text: str) -> str:
    raw = text.encode("utf-8").replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()[:DIGEST_WIDTH]


def expected_identity(wrapper_name: str, wrapper_code: str, common_code: str) -> dict:
    return {
        "wrapper": wrapper_name,
        "wrapper_digest": _digest(wrapper_code),
        "common_digest": _digest(common_code),
    }


def mismatch(engine: str, expected: dict, reported: dict | None) -> str:
    from src.kernel.batch_fault_metrics import fault_inc
    if not reported:
        fault_inc("wrapper_identity_mismatch", detail=engine)
        return (f"{engine} wrapper 未上报执行身份：沙箱执行的不是本次写入的 "
                f"wrapper({expected.get('wrapper_digest', '')})，发布未覆盖或被旧文件替换")
    diffs = [k for k in ("wrapper_digest", "common_digest")
             if reported.get(k) != expected.get(k)]
    if not diffs:
        return ""
    fault_inc("wrapper_identity_mismatch", detail=engine)
    return (f"{engine} wrapper 内容与代码树不一致（{', '.join(diffs)}）：沙箱执行 "
            f"wrapper={reported.get('wrapper_digest', '?')} "
            f"common={reported.get('common_digest', '?')}，代码树为 "
            f"wrapper={expected.get('wrapper_digest', '?')} "
            f"common={expected.get('common_digest', '?')}")
