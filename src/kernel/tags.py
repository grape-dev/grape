from __future__ import annotations

import json
from typing import Any, Iterable

MAX_TAGS = 3
MAX_TAG_LEN = 12
VALID_SOURCES = ("manual", "auto")


def _entry(item: Any) -> tuple[str, str] | None:
    source = "manual"
    if isinstance(item, dict):
        name = str(item.get("name") or "").strip()
        src = str(item.get("source") or "").strip().lower()
        if src in VALID_SOURCES:
            source = src
    else:
        name = str(item or "").strip()
    if not name:
        return None
    return name, source


def _normalize(items: Iterable[Any], limit: int | None = None) -> list[dict[str, str]]:
    seen: dict[str, int] = {}
    out: list[dict[str, str]] = []
    for item in items or []:
        parsed = _entry(item)
        if parsed is None:
            continue
        name, source = parsed
        key = name.lower()
        if key in seen:
            idx = seen[key]
            if source == "manual" and out[idx]["source"] != "manual":
                out[idx]["source"] = "manual"
            continue
        seen[key] = len(out)
        out.append({"name": name, "source": source})
    if limit is not None and limit >= 0:
        return out[:limit]
    return out


def parse_tags(raw: Any, limit: int | None = None) -> list[dict[str, str]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        return _normalize([raw], limit)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                data = json.loads(text)
            except (ValueError, TypeError):
                return []
            if isinstance(data, list):
                return _normalize(data, limit)
            return []
        text = text.replace("，", ",")
        parts = [p.strip() for p in text.split(",")]
        return _normalize(parts, limit)
    if isinstance(raw, (list, tuple, set)):
        return _normalize(raw, limit)
    return []


def prepare_tags(raw: Any, limit: int = MAX_TAGS) -> tuple[list[dict[str, str]], list[str]]:
    normalized = parse_tags(raw, limit=None)
    kept = normalized[:limit]
    overflow = [t["name"] for t in normalized[limit:]]
    return kept, overflow


def oversized_tags(items: Any, max_len: int = MAX_TAG_LEN) -> list[str]:
    out: list[str] = []
    for item in items or []:
        parsed = _entry(item)
        if parsed is None:
            continue
        name = parsed[0]
        if len(name) > max_len:
            out.append(name)
    return out


def encode_tags(items: Any, limit: int | None = None) -> str:
    normalized = parse_tags(items, limit=limit)
    if not normalized:
        return ""
    return json.dumps(normalized, ensure_ascii=False)


def merge_tags(existing: Any, incoming: Any, limit: int = MAX_TAGS) -> list[dict[str, str]]:
    merged = [t for t in parse_tags(existing, limit=None) if t["source"] == "manual"]
    seen = {t["name"].lower() for t in merged}
    for item in parse_tags(incoming, limit=None):
        key = item["name"].lower()
        if key in seen:
            continue
        merged.append({"name": item["name"], "source": item["source"]})
        seen.add(key)
        if len(merged) >= limit:
            break
    return merged[:limit]


COMMON_TAG_CANDIDATES = (
    "AI", "自动化", "测试", "部署", "代码评审", "文档", "运维", "开发",
    "安全", "监控", "数据", "协作",
)


def suggest_tags(name: str = "", description: str = "",
                 candidates: Iterable[str] | None = None,
                 limit: int = MAX_TAGS) -> list[str]:
    base = list(candidates or COMMON_TAG_CANDIDATES)
    text = f"{name} {description}".lower()
    hits: list[str] = []
    for tag in base:
        if tag.lower() in text and tag not in hits:
            hits.append(tag)
            if len(hits) >= limit:
                break
    return hits
