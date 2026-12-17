"""沙箱 wrapper 的执行身份核对。

wrapper 在沙箱内以 `/tmp/<name>` 运行，正文与公共模块由本次代码树写入；写入
未落地、`/tmp` 残留旧版或 worker 发布未覆盖时，跑的不是这份代码——引擎随后
只以 CLI usage 文本 exit=1。身份事件把这一差异显式报出，并把该 provider 实际
执行的版本留在任务日志里。

指纹对正文按 LF 归一后取 sha256 前 12 位：沙箱落盘与代码树正文的换行形态
不影响比对，内容有差异则必然不同。
"""
from __future__ import annotations

import hashlib

IDENTITY_EVENT = "wrapper_start"


def _digest(text: str) -> str:
    raw = text.encode("utf-8").replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()[:12]


def expected_identity(wrapper_name: str, wrapper_code: str, common_code: str) -> dict:
    """本次写入沙箱的两份文件应产生的内容指纹。"""
    return {
        "wrapper": wrapper_name,
        "wrapper_digest": _digest(wrapper_code),
        "common_digest": _digest(common_code),
    }


def mismatch(engine: str, expected: dict, reported: dict | None) -> str:
    """返回空串表示一致；否则返回可进 task_errors 的诊断文本。"""
    if not reported:
        return (f"{engine} wrapper 未上报执行身份：沙箱执行的不是本次写入的 "
                f"wrapper({expected.get('wrapper_digest', '')})，发布未覆盖或被旧文件替换")
    diffs = [k for k in ("wrapper_digest", "common_digest")
             if reported.get(k) != expected.get(k)]
    if not diffs:
        return ""
    return (f"{engine} wrapper 内容与代码树不一致（{', '.join(diffs)}）：沙箱执行 "
            f"wrapper={reported.get('wrapper_digest', '?')} "
            f"common={reported.get('common_digest', '?')}，代码树为 "
            f"wrapper={expected.get('wrapper_digest', '?')} "
            f"common={expected.get('common_digest', '?')}")