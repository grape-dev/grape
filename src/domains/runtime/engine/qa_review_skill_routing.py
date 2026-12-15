from __future__ import annotations

import re

SKILL_VALIDATOR_SKILLS = frozenset({
    "grape-skill-validator",
    "skill-validator",
    "skill-batch-validator",
})

GENERIC_PR_REVIEW_SKILL = "qa"

TARGET_SKILL = "skill"
TARGET_GENERIC = "generic"
TARGET_UNKNOWN = "unknown"

REASON_PLATFORM_SKILL_FALSE = "platform_skill_false"
REASON_PLATFORM_SKILL_TRUE = "platform_skill_true"
REASON_PRODUCT_NON_SKILL = "product_non_skill"
REASON_PRODUCT_SKILL = "product_skill"
REASON_SIGNAL_MISSING = "signal_missing"
REASON_ALREADY_GENERIC = "configured_skill_already_generic"
REASON_NOT_VALIDATOR = "configured_skill_not_validator"
REASON_KEEP_SKILL_ROUTE = "target_is_skill"
REASON_ROUTED = "routed_to_generic"

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})

#: A2A ``context`` 文本里的 ``platform_skill=true/false`` 声明（Issue #6104 复审）：
#: A2A 落库 payload 只透传白名单键，显式声明常只出现在自然语言 context，
#: 故在纯函数信号提取层兜底解析，避免 A2A 触发路径恒判 unknown。
_CONTEXT_PLATFORM_SKILL_RE = re.compile(
    r"platform_skill\s*[=:]\s*[\"']?(true|false|1|0|yes|no|on|off)\b",
    re.IGNORECASE)

_SKILL_FILE_BASENAME = "skill.md"
_SKILL_ROOT_PREFIX = "/skills/"
_SKILL_GLOBAL_MARKER = "/.grape/skills/"
_SKILL_SUBDIR_MARKERS = ("/references/", "/scripts/", "/templates/", "/agents/")


def parse_platform_skill(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return None


def _normalize_path(path) -> str:
    text = str(path or "").strip().replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    return "/" + text.lstrip("/")


def is_skill_artifact_path(path) -> bool:
    normalized = _normalize_path(path)
    basename = normalized.rsplit("/", 1)[-1].lower()
    if basename == _SKILL_FILE_BASENAME:
        return True
    lowered = normalized.lower()
    if not (lowered.startswith(_SKILL_ROOT_PREFIX)
            or _SKILL_GLOBAL_MARKER in lowered):
        return False
    return any(marker in lowered for marker in _SKILL_SUBDIR_MARKERS)


def classify_review_target(*, platform_skill=None, changed_files=None) -> tuple[str, str]:
    declared = parse_platform_skill(platform_skill)
    if declared is False:
        return TARGET_GENERIC, REASON_PLATFORM_SKILL_FALSE
    if declared is True:
        return TARGET_SKILL, REASON_PLATFORM_SKILL_TRUE
    if changed_files:
        files = list(changed_files)
        if any(is_skill_artifact_path(p) for p in files):
            return TARGET_SKILL, REASON_PRODUCT_SKILL
        return TARGET_GENERIC, REASON_PRODUCT_NON_SKILL
    return TARGET_UNKNOWN, REASON_SIGNAL_MISSING


def _is_validator_skill(skill_name: str) -> bool:
    return (skill_name or "").strip().lower() in SKILL_VALIDATOR_SKILLS


def route_qa_review_skill(configured_skill, *, platform_skill=None,
                          changed_files=None, generic_skill=GENERIC_PR_REVIEW_SKILL) -> dict:
    configured = (configured_skill or "").strip()
    target, reason = classify_review_target(
        platform_skill=platform_skill, changed_files=changed_files)
    out = {
        "target": target,
        "reason": reason,
        "configured_skill": configured,
        "skill_name": configured,
        "routed": False,
        "generic_skill": generic_skill,
    }
    if target != TARGET_GENERIC:
        out["reason"] = REASON_KEEP_SKILL_ROUTE if target == TARGET_SKILL else reason
        return out
    if not _is_validator_skill(configured):
        if configured:
            out["reason"] = REASON_ALREADY_GENERIC
        else:
            out["reason"] = REASON_NOT_VALIDATOR
        return out
    target_skill = (generic_skill or "").strip()
    if not target_skill or target_skill == configured:
        return out
    out["skill_name"] = target_skill
    out["routed"] = True
    out["reason"] = REASON_ROUTED
    return out


def _collect_path(value, paths: list) -> None:
    if isinstance(value, dict):
        path = value.get("path") or value.get("new_path") or value.get("old_path")
        if path:
            _append_path(path, paths)
    elif isinstance(value, str):
        _append_path(value, paths)


def _append_path(path, paths: list) -> None:
    text = str(path or "").strip()
    if text and text not in paths:
        paths.append(text)


def _platform_skill_from_context(context) -> bool | None:
    if not context:
        return None
    match = _CONTEXT_PLATFORM_SKILL_RE.search(str(context))
    if not match:
        return None
    text = match.group(1).lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return None


def extract_review_signals(evt) -> dict:
    evt = evt if isinstance(evt, dict) else {}
    payload = evt.get("payload")
    if not isinstance(payload, dict):
        payload = {}

    platform = evt.get("platform_skill")
    if platform is None:
        platform = payload.get("platform_skill")
    if platform is None:
        for key in ("spec", "requirement", "spec_info"):
            block = payload.get(key)
            if isinstance(block, dict) and block.get("platform_skill") is not None:
                platform = block.get("platform_skill")
                break
    if platform is None:
        platform = _platform_skill_from_context(payload.get("context"))

    paths: list = []
    for item in evt.get("_pr_diff_files") or []:
        _append_path(item, paths)
    _payload_diff = payload.get("_pr_diff_files")
    if isinstance(_payload_diff, list):
        for item in _payload_diff:
            _append_path(item, paths)

    payload_files = payload.get("files")
    if isinstance(payload_files, dict):
        for bucket in ("added", "modified", "deleted"):
            for item in payload_files.get(bucket) or []:
                _collect_path(item, paths)
    elif isinstance(payload_files, list):
        for item in payload_files:
            _collect_path(item, paths)

    for key in ("changed_files", "modified_files", "files_changed"):
        value = payload.get(key)
        if isinstance(value, list):
            for item in value:
                _collect_path(item, paths)

    return {
        "platform_skill": platform,
        "changed_files": paths or None,
    }