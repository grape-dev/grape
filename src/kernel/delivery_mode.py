from __future__ import annotations

import logging
import os

log = logging.getLogger("devops-bot")

DELIVERY_MODE_FIELD = "delivery_mode"
DELIVERY_MODE_SOURCE_FIELD = "delivery_mode_source"
_DELIVERY_MODE_SOURCES = frozenset(("payload", "node", "pipeline", "skill", "default"))
DELIVERY_MODE_CODE_PR = "code_pr"
DELIVERY_MODE_WORKSPACE_ARTIFACT = "workspace_artifact"
DELIVERY_MODE_MANUAL_PUBLISH = "manual_publish"
DELIVERY_MODE_DEFERRED_PR = "deferred_pr"
DELIVERY_MODE_DISPATCH_ONLY = "dispatch_only"
DELIVERY_MODES = frozenset((
    DELIVERY_MODE_CODE_PR,
    DELIVERY_MODE_WORKSPACE_ARTIFACT,
    DELIVERY_MODE_MANUAL_PUBLISH,
    DELIVERY_MODE_DEFERRED_PR,
    DELIVERY_MODE_DISPATCH_ONLY,
))
NON_CODE_PR_DELIVERY_MODES = frozenset((
    DELIVERY_MODE_WORKSPACE_ARTIFACT,
    DELIVERY_MODE_MANUAL_PUBLISH,
    DELIVERY_MODE_DEFERRED_PR,
    DELIVERY_MODE_DISPATCH_ONLY,
))
DEFAULT_DELIVERY_MODE = DELIVERY_MODE_CODE_PR


def normalize_delivery_mode(value) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in DELIVERY_MODES else ""


def delivery_mode_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    return normalize_delivery_mode(payload.get(DELIVERY_MODE_FIELD))


def is_non_code_pr_mode(value) -> bool:
    mode = normalize_delivery_mode(value)
    return bool(mode and mode != DELIVERY_MODE_CODE_PR)


def _declared_mode(source: str, obj) -> tuple:
    if not isinstance(obj, dict):
        return "", ""
    raw = obj.get(DELIVERY_MODE_FIELD)
    if raw in (None, ""):
        adv = obj.get("advanced_options")
        if isinstance(adv, dict):
            raw = adv.get(DELIVERY_MODE_FIELD)
    mode = normalize_delivery_mode(raw)
    if mode:
        src = source
        if source == "payload":
            stored = str(obj.get(DELIVERY_MODE_SOURCE_FIELD) or "").strip().lower()
            if stored in _DELIVERY_MODE_SOURCES:
                src = stored
        return mode, src
    if raw not in (None, ""):
        log.warning("delivery_mode: ignore invalid value %r from %s", raw, source)
    return "", ""


def resolve_delivery_mode(payload=None, node=None, pipeline=None, skill=None,
                          default: str = DEFAULT_DELIVERY_MODE) -> dict:
    for source, obj in (("payload", payload), ("node", node),
                        ("pipeline", pipeline), ("skill", skill)):
        mode, src = _declared_mode(source, obj)
        if mode:
            return {DELIVERY_MODE_FIELD: mode,
                    DELIVERY_MODE_SOURCE_FIELD: src}
    return {DELIVERY_MODE_FIELD: normalize_delivery_mode(default) or DELIVERY_MODE_CODE_PR,
            DELIVERY_MODE_SOURCE_FIELD: "default"}


def _skill_md_path(skill_name: str = "", cwd: str = "",
                   skill_path: str = "") -> str:
    sp = str(skill_path or "").strip()
    candidates = []
    if sp:
        if os.path.basename(sp) == "SKILL.md" and os.path.isfile(sp):
            return sp
        candidates.append(os.path.join(sp, "SKILL.md"))
        try:
            from src.kernel.config import SKILLS_DIR
            candidates.append(os.path.join(SKILLS_DIR, sp, "SKILL.md"))
        except (ImportError, AttributeError, OSError) as _e:
            log.debug(f"delivery_mode: SKILLS_DIR resolve failed: {type(_e).__name__}: {_e}")
    name = str(skill_name or "").strip()
    if name:
        try:
            from src.kernel.config import resolve_official_skill_path
            resolved = resolve_official_skill_path(name)
            if resolved:
                candidates.append(resolved)
        except (ImportError, AttributeError, OSError, ValueError) as _e:
            log.debug(f"delivery_mode: resolve_official_skill_path failed for "
                      f"{name}: {type(_e).__name__}: {_e}")
    if name and cwd:
        candidates.append(os.path.join(str(cwd), ".skills", name, "SKILL.md"))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


def load_skill_delivery_declaration(skill_name: str = "", cwd: str = "",
                                    skill_path: str = "") -> dict:
    path = _skill_md_path(skill_name=skill_name, cwd=cwd, skill_path=skill_path)
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        log.warning("delivery_mode: read skill %s failed: %s", path, e)
        return {}
    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}
    try:
        import yaml
        fm = yaml.safe_load(parts[1])
    except Exception as e:
        log.warning("delivery_mode: parse skill %s frontmatter failed: %s", path, e)
        return {}
    if not isinstance(fm, dict):
        return {}
    out = {}
    raw = fm.get(DELIVERY_MODE_FIELD)
    if raw not in (None, ""):
        out[DELIVERY_MODE_FIELD] = raw
    adv = fm.get("advanced_options")
    if isinstance(adv, dict) and adv.get(DELIVERY_MODE_FIELD) not in (None, ""):
        out["advanced_options"] = {DELIVERY_MODE_FIELD: adv.get(DELIVERY_MODE_FIELD)}
    return out
