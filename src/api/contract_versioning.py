
from __future__ import annotations

import json
import os
import re
from typing import NamedTuple

CONTRACT_VERSION = "2.3.1rc1"

PRODUCTION_VERSION = "2.3.0"

PRERELEASE_LABELS = ("a", "b", "rc")

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?$")

_LABEL_RANK = {"a": 0, "b": 1, "rc": 2, None: 3}

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_BASELINE_PATH = os.path.join(_REPO_ROOT, "help", "api", "openapi-baseline.json")

CHANGELOG_KEYS = ("version", "added", "removed", "deprecated", "breaking")


class VersionInfo(NamedTuple):

    major: int
    minor: int
    patch: int
    label: str | None
    num: int | None


def parse_version(text) -> VersionInfo | None:
    if not isinstance(text, str):
        return None
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    return VersionInfo(
        major=int(m.group(1)),
        minor=int(m.group(2)),
        patch=int(m.group(3)),
        label=m.group(4),
        num=int(m.group(5)) if m.group(5) is not None else None,
    )


def is_prerelease(text) -> bool:
    parsed = parse_version(text)
    return bool(parsed and parsed.label is not None)


def base_version(text):
    parsed = parse_version(text)
    if not parsed:
        return None
    return f"{parsed.major}.{parsed.minor}.{parsed.patch}"


def _sort_key(parsed: VersionInfo | None) -> tuple:
    if not parsed:
        return ()
    return (parsed.major, parsed.minor, parsed.patch,
            _LABEL_RANK.get(parsed.label, 3), parsed.num or 0)


def compare_versions(left, right) -> int:
    key_l = _sort_key(parse_version(left))
    key_r = _sort_key(parse_version(right))
    if key_l == key_r:
        return 0
    return -1 if key_l < key_r else 1


def _successor_bases(current: VersionInfo):
    return [(current.major, current.minor, current.patch + 1),
            (current.major, current.minor + 1, 0)]


def legal_successors(current) -> list:
    parsed = parse_version(current)
    if not parsed:
        return []
    base = f"{parsed.major}.{parsed.minor}.{parsed.patch}"
    if parsed.label is not None:
        later_labels = [lbl for lbl in PRERELEASE_LABELS
                        if PRERELEASE_LABELS.index(lbl) > PRERELEASE_LABELS.index(parsed.label)]
        return [f"{base}{lbl}1" for lbl in later_labels] + [base]
    result = []
    for base_major, base_minor, base_patch in _successor_bases(parsed):
        base = f"{base_major}.{base_minor}.{base_patch}"
        for lbl in PRERELEASE_LABELS:
            result.append(f"{base}{lbl}1")
        result.append(base)
    return result


def check_successor(current, candidate) -> list:
    cur = parse_version(current)
    cand = parse_version(candidate)
    if cur is None:
        return [f"无法解析现网版本号 {current!r}：应形如 2.2.0（可带 a1/b1/rc1 后缀）"]
    if cand is None:
        return [f"无法解析候选版本号 {candidate!r}：应形如 2.3.0a1 / 2.3.0（不带 v 前缀）"]
    if compare_versions(candidate, current) == 0:
        return [f"版本未递进：候选 {candidate} 与现网 {current} 相同，bump 必须产生新版本号"]
    if compare_versions(candidate, current) < 0:
        return [f"版本回退：候选 {candidate} 低于现网 {current}，契约版本只允许向前递进"]
    if candidate in legal_successors(current):
        return []
    legal_base = [f"{ma}.{mi}.{pa}" for ma, mi, pa in _successor_bases(cur)]
    return [
        f"跳版违规：现网 {current} 只能递进到 "
        f"{legal_base[0]} 或 {legal_base[1]}（可带 a/b/rc 预发布后缀，如 2.3.0a1），"
        f"实际候选 {candidate} 跨过了中间的版本号——中间版本从未部署现网。"
    ]


def promote(prerelease):
    base = base_version(prerelease)
    if base is None:
        raise ValueError(f"无法解析版本号 {prerelease!r}")
    return base


def load_contract_baseline(path=None) -> dict:
    baseline_path = path or DEFAULT_BASELINE_PATH
    empty = {"paths": {}, "meta": {}}
    try:
        with open(baseline_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    paths = data.get("paths")
    if not isinstance(paths, dict):
        paths = {}
    meta = data.get("x-changelog") or data.get("info", {}).get("x-changelog") or {}
    if not isinstance(meta, dict):
        meta = {}
    return {"paths": paths, "meta": meta}


def _is_deprecated(ops) -> bool:
    if not isinstance(ops, dict):
        return False
    return any(isinstance(op, dict) and op.get("deprecated") is True for op in ops.values())


def build_changelog(current_paths, baseline_paths=None, version=None, meta=None) -> dict:
    changelog = {
        "version": version or CONTRACT_VERSION,
        "added": [],
        "removed": [],
        "deprecated": sorted(p for p, ops in (current_paths or {}).items() if _is_deprecated(ops)),
        "baseline_available": baseline_paths is not None,
    }
    try:
        import json as _json, pathlib as _pl
        _ro = _pl.Path(__file__).resolve().parent.parent.parent / "contracts" / "required_operations.json"
        if _ro.is_file():
            _bc = (_json.loads(_ro.read_text(encoding="utf-8")) or {}).get("breaking_changes")
            if isinstance(_bc, dict) and _bc.get("changes"):
                changelog["breaking"] = _bc["changes"]
                changelog["breaking_version"] = _bc.get("version") or changelog["version"]
    except Exception:
        pass
    meta = meta or {}
    for key in ("change_reason", "source_commit", "updated_at"):
        if meta.get(key):
            changelog[key] = meta[key]
    if baseline_paths is None:
        return changelog
    current = set((current_paths or {}).keys())
    baseline = set(baseline_paths.keys())
    changelog["added"] = sorted(current - baseline)
    changelog["removed"] = sorted(baseline - current)
    return changelog
