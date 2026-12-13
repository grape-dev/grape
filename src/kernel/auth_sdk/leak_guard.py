"""会话 token 泄漏检测与即时吊销（Issue #6562）。

背景：worker 模式下凭据以 0600 文件（`GRAPE_AUTH_FILE`）投递给子进程，模型/脚本仍可能
把文件内容贴进任务产出（结论、日志、评论）。业界做法是「泄漏即吊销」：检测到明文
凭据立刻作废，把泄漏从一个长期窗口缩成一次性事件。

判据（宁严不松，但不误伤）：
- 只认 ``tk_`` 前缀 + 长度 ≥ 24 的连续串（`token_urlsafe(32)` 为 43 字符）；
- 必须能在 ``session_api_tokens`` 按 sha256 命中（否则是伪造/已失效串，不动）；
- 给了 ``session_key`` 时只处理该会话自己的 token（不跨会话吊销）；
- 只删被泄漏的那一枚，不连带同会话仍在使用的其它 token。
"""
from __future__ import annotations

import re

from src.kernel.auth_sdk.auth_token import _sha256
from src.kernel.config import log
from src.kernel.ports import tokens as _tokens

_TK_RE = re.compile(r"tk_[A-Za-z0-9_\-]{24,}")


def scan_and_revoke(text: str, *, session_key: str = "", kind: str = "session") -> dict:
    """扫描文本中的会话 token 明文，命中即吊销。

    返回 ``{"hits", "revoked", "sessions"}``；``hits`` 为命中的不同 token 数，
    ``revoked`` 为实际删除行数之和，``sessions`` 为涉事会话键。
    """
    seen: set[str] = set()
    sessions: set[str] = set()
    revoked = 0
    for m in _TK_RE.finditer(text or ""):
        tok = m.group(0)
        sha = _sha256(tok)
        if sha in seen:
            continue
        seen.add(sha)
        try:
            row = _tokens.session_token_by_sha(sha, kind=kind)
        except Exception as e:  # 端口异常不当作「无泄漏」：留痕后继续处理其余命中
            log.warning(f"leak_guard: token lookup failed: {e}")
            continue
        if not row:
            continue
        row_key = str(row[1] or "")
        if session_key and row_key != str(session_key):
            continue
        try:
            _n = int(_tokens.session_token_delete_by_sha(sha) or 0)
            revoked += _n
            sessions.add(row_key)
            if _n:
                # Issue #6562：吊销必须可追溯——审计写进通用流水（best-effort）。
                try:
                    from src.kernel.auth_sdk.audit import audit_session_token_event
                    audit_session_token_event(
                        "leak", row_key, token_sha_prefix=sha[:16], actor="leak_guard",
                        detail=f"revoked sha_prefix={sha[:12]} kind={kind}")
                except Exception as _ae:  # noqa: BLE001
                    log.warning(f"leak_guard: audit failed for session {row_key}: {_ae}")
        except Exception as e:
            log.warning(f"leak_guard: revoke failed for session {row_key}: {e}")
    return {"hits": len(seen), "revoked": revoked, "sessions": sorted(sessions)}


def scan_task_output(result_text: str, *, session_key: str = "", source: str = "",
                     extra_text: str = "") -> dict:
    """任务终态产出的泄漏检查（Issue #6562）：扫描 + 吊销 + 指标 + 留痕。

    所有把 agent 产出落库的终态路径（worker complete / 自报完成）都应调用本入口，
    避免只覆盖一条路径而让另一条路径继续把明文留在库里。失败只留痕，不阻断收尾。
    """
    try:
        out = scan_and_revoke(f"{result_text or ''}\n{extra_text or ''}",
                              session_key=session_key)
    except Exception as exc:  # noqa: BLE001 - 扫描失败不得反噬任务收尾
        log.warning(f"leak_guard: scan failed task={session_key} source={source}: {exc}")
        return {"hits": 0, "revoked": 0, "sessions": []}
    if out.get("revoked"):
        log.error(f"leak_guard: session token leaked in {source or 'task output'} "
                  f"task={session_key} → revoked {out}")
    # 指标由调用方（域层）记：kernel 不得 import domains（check-arch R1 硬约束）。
    return out
