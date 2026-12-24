from __future__ import annotations

import re

_MAX_CONCLUSION = 1200
_MAX_SUMMARY = 600
_MAX_ITEM = 360
_MAX_ITEMS = 8
_MAX_TOTAL_ITEMS = 16

_VERIFY_RE = re.compile(
    r"(?i)(pytest|pyspec|unittest|\btests?\b|ruff|flake8|\blint\b|"
    r"\bbuild\b|编译|构建|pre-pr-check|敏感扫描|安全扫描|"
    r"回归验证|复跑|\bpassed\b|用例复跑|本地复跑|测试结果|验证结果)")
_RISK_RE = re.compile(
    r"(?i)(风险|未决|未完成|阻塞|待确认|待人工|待审核|后续|遗留|"
    r"\boptional\b|\bnit\b|\btodo\b|\bfollow[- ]?up\b|"
    r"\bwarning\b|\berror\b|\bfailed\b)")
_REUSE_RE = re.compile(
    r"(?i)(根因|经验|教训|注意|避免|建议|\bagent feedback\b|实锤|"
    r"以后|下次|可复用|沉淀|坑)")
_NO_REUSE_RE = re.compile(
    r"(?i)(无新增|无可执行|未发现|无建议|未上报|无需|没有(?:明确)?建议)")
_FEEDBACK_RE = re.compile(r"(?i)\bagent feedback\b|反馈审视|feedback\s*#?\d+")

_DONE_VALUES = {"", "done", "complete", "completed", "完成", "已解决", "无"}


def _clip(value: object, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item.strip())
    return out


def _as_items(value: object, limit: int = _MAX_ITEM,
              max_items: int = _MAX_ITEMS) -> list[str]:
    if value is None:
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            item = " / ".join(str(v) for v in item.values() if str(v or "").strip())
        text = _clip(item, limit)
        if text:
            out.append(text)
    return _dedupe(out)[:max_items]


def build_digest(output: object, *, title: str = "", agent_type: str = "",
                 status: str = "", task_id: str = "", errors: str = "") -> dict:
    if not isinstance(output, dict):
        output = {"conclusion": output or ""}
    conclusion = _clip(
        output.get("conclusion") or output.get("issue_summary") or "", _MAX_CONCLUSION)
    issue_summary = _clip(output.get("issue_summary") or "", _MAX_SUMMARY)
    actions = _as_items(output.get("actions"))
    artifacts = _as_items(output.get("artifacts"))
    next_step = _clip(output.get("next_step") or "", 200)

    verification = [a for a in actions if _VERIFY_RE.search(a)]
    changes = [a for a in actions
               if a not in verification and not _FEEDBACK_RE.search(a)]
    risks = [a for a in actions
             if a not in verification and _RISK_RE.search(a)]
    reusable = [a for a in actions
                if _REUSE_RE.search(a) and not _NO_REUSE_RE.search(a)]
    if conclusion and _REUSE_RE.search(conclusion) \
            and not _NO_REUSE_RE.search(conclusion):
        reusable.insert(0, conclusion)

    changes = changes[:_MAX_ITEMS]
    verification = verification[:_MAX_ITEMS]
    risks = _dedupe(risks)[:6]
    reusable = _dedupe(reusable)[:_MAX_ITEMS]
    total = changes + verification + risks + artifacts
    if len(total) > _MAX_TOTAL_ITEMS:
        keep = _MAX_TOTAL_ITEMS
        changes = changes[: max(0, keep - len(verification) - len(risks))]
    return {
        "title": _clip(title, 200),
        "agent_type": _clip(agent_type, 40),
        "status": _clip(status, 40),
        "task_id": _clip(task_id, 80),
        "conclusion": conclusion,
        "issue_summary": issue_summary,
        "changes": changes,
        "verification": verification,
        "artifacts": artifacts,
        "risks": risks,
        "next_step": next_step,
        "reusable": reusable,
        "errors": _clip(errors, 400),
    }


def digest_has_content(digest: dict) -> bool:
    return bool(
        (digest or {}).get("conclusion")
        or (digest or {}).get("changes")
        or (digest or {}).get("verification")
        or (digest or {}).get("artifacts")
    )


def _render_items(lines: list[str], heading: str, items: list[str]) -> None:
    if not items:
        return
    lines += ["", heading]
    lines += [f"- {item}" for item in items]


def render_digest(digest: dict, heading_level: int = 3) -> str:
    if not digest_has_content(digest):
        return ""
    prefix = "#" * max(1, min(6, heading_level))
    meta = []
    if digest.get("agent_type"):
        meta.append(str(digest["agent_type"]))
    if digest.get("status"):
        meta.append(str(digest["status"]))
    if digest.get("task_id"):
        meta.append(f"task={digest['task_id']}")
    lines: list[str] = []
    if digest.get("title"):
        lines.append(f"{prefix} {digest['title']}")
    if meta:
        lines.append(f"> {' / '.join(meta)}")
    if digest.get("conclusion"):
        lines += ["", "**结论**", str(digest["conclusion"])]
    _render_items(lines, "**关键动作**", digest.get("changes") or [])
    _render_items(lines, "**验证证据**", digest.get("verification") or [])
    _render_items(lines, "**产物**", digest.get("artifacts") or [])
    _render_items(lines, "**风险与后续**", digest.get("risks") or [])
    next_step = digest.get("next_step") or ""
    if next_step and next_step.lower() not in _DONE_VALUES:
        lines += ["", "**执行时后续**", f"- {next_step}"]
    if digest.get("errors"):
        lines += ["", "**错误**", f"- {digest['errors']}"]
    return "\n".join(lines).strip()


def render_compact(digest: dict) -> str:
    return _clip(digest.get("issue_summary") or digest.get("conclusion") or "", 300)


def render_reusable(digest: dict) -> str:
    if not digest_has_content(digest):
        return ""
    lines: list[str] = []
    _render_items(lines, "**可复用经验**", digest.get("reusable") or [])
    return "\n".join(lines).strip()
