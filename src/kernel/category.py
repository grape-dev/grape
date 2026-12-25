from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable

KEEP_L1_IDS = (1001, 1002, 1010)

CATEGORY_DICT_SEED = [
    ("", 1, "IT研发", "it-rd", "💻", 1),
    ("it-rd", 2, "研发工程", "it-rd-engineering", "🧱", 1),
    ("it-rd", 2, "AI应用", "it-rd-ai-app", "🤖", 2),
    ("it-rd", 2, "基础设施", "it-rd-infra", "☁", 3),
    ("it-rd", 2, "测试与质量", "it-rd-test-quality", "🧪", 4),
    ("it-rd", 2, "移动开发", "it-rd-mobile-dev", "📱", 5),
    ("it-rd", 2, "运维与观测", "it-rd-ops-observability", "📊", 6),
    ("it-rd", 2, "安全与合规", "it-rd-security-compliance", "🛡", 7),
    ("it-rd", 2, "成本治理", "it-rd-cost-governance", "💰", 8),
    ("it-rd", 2, "grape平台应用", "it-rd-grape-platform", "🍇", 9),
    ("", 1, "运营域", "operations", "📈", 2),
    ("operations", 2, "用户与增长", "ops-user-growth", "🚀", 1),
    ("operations", 2, "内容与商品", "ops-content-goods", "🛒", 2),
    ("operations", 2, "渠道与营销", "ops-channel-marketing", "📣", 3),
    ("operations", 2, "客户体验", "ops-customer-experience", "😊", 4),
    ("operations", 2, "文档与知识管理", "ops-doc-knowledge", "📚", 5),
    ("operations", 2, "经营研究", "ops-business-research", "🔎", 6),
    ("operations", 2, "资源与成本", "ops-resource-cost", "🧮", 7),
    ("operations", 2, "流程运营", "ops-process-ops", "🔁", 8),
    ("", 1, "客户支持", "customer-support", "🎧", 3),
    ("customer-support", 2, "客户服务", "cs-customer-service", "💬", 1),
    ("customer-support", 2, "售前支持", "cs-pre-sales", "🤝", 2),
    ("customer-support", 2, "售后与技术支持", "cs-after-sales-tech", "🛠", 3),
    ("", 1, "人力资源", "hr", "👥", 4),
    ("hr", 2, "招聘与录用", "hr-recruiting", "🧑‍💼", 1),
    ("hr", 2, "培训与发展", "hr-training", "🎓", 2),
    ("hr", 2, "绩效与组织", "hr-performance-org", "🏢", 3),
    ("", 1, "财务与会计", "finance", "💰", 5),
    ("finance", 2, "费用与报销", "fin-expense-reimburse", "🧾", 1),
    ("finance", 2, "应收应付", "fin-receivable-payable", "📑", 2),
    ("finance", 2, "财务分析与合规", "fin-analysis-compliance", "📉", 3),
    ("", 1, "供应链与采购", "supply-chain", "🚚", 6),
    ("supply-chain", 2, "采购管理", "scm-procurement", "📦", 1),
    ("supply-chain", 2, "仓储物流", "scm-warehousing-logistics", "🏬", 2),
    ("supply-chain", 2, "供应商协同", "scm-supplier-collab", "🤝", 3),
    ("", 1, "生产制造", "manufacturing", "🏭", 7),
    ("manufacturing", 2, "生产计划", "mfg-production-planning", "🗓", 1),
    ("manufacturing", 2, "质量控制", "mfg-quality-control", "🔬", 2),
    ("manufacturing", 2, "生产制造", "mfg-production", "⚙", 3),
    ("", 1, "销售域", "sales", "🤝", 8),
    ("sales", 2, "营销与增长", "sales-marketing-growth", "📣", 1),
    ("sales", 2, "市场调研", "sales-market-research", "🔎", 2),
    ("sales", 2, "商机跟进", "sales-opportunity-followup", "🎯", 3),
    ("", 1, "办公协作", "collaboration", "🗂", 9),
    ("collaboration", 2, "行政办公", "collab-admin-office", "🏢", 1),
    ("collaboration", 2, "数据分析", "collab-data-analysis", "📊", 2),
    ("", 1, "其他", "other", "📌", 10),
    ("other", 2, "个人生活", "other-personal-life", "🌱", 1),
    ("other", 2, "其他", "other-misc", "📌", 2),
]


LEGACY_CATEGORY_ALIASES = {
    "skill-dev": "it-rd-grape-platform",
    "iac": "it-rd-infra",
    "general": "other-misc",
    "content": "ops-content-goods",
    "ai": "it-rd-ai-app",
    "swarm-dev": "it-rd-engineering",
}

_alias_warned: set[str] = set()


def alias_target(slug: str, max_hops: int = 4) -> str:
    key = (slug or "").strip()
    seen: set[str] = set()
    for _ in range(max(1, int(max_hops))):
        nxt = LEGACY_CATEGORY_ALIASES.get(key)
        if not nxt or nxt == key or nxt in seen:
            break
        seen.add(key)
        key = nxt
    return key


def canonical_category_slug(slug: str,
                            logger: logging.Logger | None = None) -> str:
    key = (slug or "").strip()
    if not key:
        return slug or ""
    target = alias_target(key)
    if target == key:
        return key
    log = logger or logging.getLogger(__name__)
    if key not in _alias_warned:
        _alias_warned.add(key)
        log.info(f"category: legacy slug '{key}' aliased to '{target}' "
                 f"(Issue #3796 transition; migrate scenes/*/scene.json to retire)")
    return target


def category_dict_seed_id(level_tuples: list, index: int) -> int:
    parent_slug, level, _name, _slug, _icon, order_num = level_tuples[index]
    if int(level) == 1:
        return 1000 + int(order_num or 0)
    parent_id = 0
    for j in range(index):
        if level_tuples[j][0] == "" and level_tuples[j][3] == parent_slug:
            parent_id = category_dict_seed_id(level_tuples, j)
            break
    return parent_id * 100 + int(order_num or 0)


def sync_category_target(new_l1: int, new_l2: int,
                          old_l1: int, old_l2: int) -> tuple[int, int]:
    n1, n2 = int(new_l1 or 0), int(new_l2 or 0)
    o1, o2 = int(old_l1 or 0), int(old_l2 or 0)
    if not n1:
        return o1, o2
    if n1 == o1 and not n2:
        return n1, o2
    return n1, n2


def lookup_slug(dict_map: dict[str, dict[str, Any]], slug: str) -> tuple[int, int]:
    item = (dict_map or {}).get((slug or "").strip())
    if not item:
        aliased = canonical_category_slug(slug)
        if aliased and aliased != (slug or "").strip():
            item = (dict_map or {}).get(aliased)
    if not item:
        return 0, 0
    if int(item.get("level") or 1) == 1:
        return int(item["id"]), 0
    return int(item.get("parent_id") or 0), int(item["id"])


def _slug_miss(log: logging.Logger, on_miss: Callable[[str], None] | None,
               slug: str, prefix: str, tail: str) -> None:
    if on_miss is not None:
        log.debug(f"{prefix} slug '{slug}' unresolved in category_dict, {tail} (aggregated per round)")
        on_miss(slug)
    else:
        log.warning(f"{prefix} slug '{slug}' not found in category_dict, {tail}")


def resolve_category_slugs(info: dict, dict_map: dict[str, dict[str, Any]],
                           logger: logging.Logger | None = None,
                           label: str = "category",
                           on_miss: Callable[[str], None] | None = None) -> tuple[int, int]:
    log = logger or logging.getLogger(__name__)
    if not dict_map:
        return 0, 0

    l1 = str(info.get("category_l1") or "").strip()
    l2 = str(info.get("category_l2") or "").strip()
    l1_id = l2_id = 0
    if l1:
        a, b = lookup_slug(dict_map, l1)
        if a:
            l1_id, l2_id = a, b
        else:
            _slug_miss(log, on_miss, l1, f"{label}: category_l1", "keep existing")
    if l2:
        a, b = lookup_slug(dict_map, l2)
        if a:
            l1_id, l2_id = a, b
        else:
            _slug_miss(log, on_miss, l2, f"{label}: category_l2", "keep existing")
    if l1_id or l2_id:
        return l1_id, l2_id

    raw = str(info.get("category") or "").strip()
    if not raw:
        return 0, 0
    l1_id = l2_id = 0
    for part in [p.strip() for p in raw.replace("\\", "/").split("/") if p.strip()]:
        a, b = lookup_slug(dict_map, part)
        if not a:
            continue
        if b:
            l1_id, l2_id = a, b
        elif not l1_id:
            l1_id = a
    if l1_id or l2_id:
        return l1_id, l2_id
    _slug_miss(log, on_miss, raw, f"{label}: category", "keep existing category")
    return 0, 0


def validate_category_slugs(slugs, dict_map: dict[str, dict[str, Any]]) -> list[str]:
    unknown: list[str] = []
    for raw in slugs or []:
        slug = (str(raw or "")).strip()
        if not slug or slug in unknown:
            continue
        if (dict_map or {}).get(slug):
            continue
        target = alias_target(slug)
        if target and target != slug and (dict_map or {}).get(target):
            continue
        unknown.append(slug)
    return unknown


def scene_category_slug_values(info: dict) -> list[str]:
    values: list[str] = []
    for key in ("category_l1", "category_l2"):
        v = str((info or {}).get(key) or "").strip()
        if v:
            values.append(v)
    raw = str((info or {}).get("category") or "").strip()
    if raw:
        values.extend(p.strip() for p in raw.replace("\\", "/").split("/") if p.strip())
    return values


def category_seed_dict_map() -> dict[str, dict[str, Any]]:
    ids = {row[3]: category_dict_seed_id(CATEGORY_DICT_SEED, i)
           for i, row in enumerate(CATEGORY_DICT_SEED)}
    m: dict[str, dict[str, Any]] = {}
    for row in CATEGORY_DICT_SEED:
        parent_slug, level, _name, slug, _icon, _order = row
        m[slug] = {"id": ids[slug], "level": int(level),
                   "parent_id": int(ids.get(parent_slug, 0)) if parent_slug else 0}
    return m


def iter_scenes_category_slugs(scenes_dir: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    if not scenes_dir or not os.path.isdir(scenes_dir):
        return result
    for entry in sorted(os.listdir(scenes_dir)):
        if entry in ("_template", "third-party", "__MACOSX", ".DS_Store", ".git"):
            continue
        json_path = os.path.join(scenes_dir, entry, "scene.json")
        if not os.path.isfile(json_path):
            continue
        try:
            with open(json_path, encoding="utf-8") as f:
                info = json.load(f)
        except Exception:
            continue
        slugs = scene_category_slug_values(info if isinstance(info, dict) else {})
        if slugs:
            result[entry] = slugs
    return result


def validate_local_scenes_categories(scenes_dir: str,
                                    dict_map: dict[str, dict[str, Any]] | None = None
                                    ) -> dict[str, list[str]]:
    if not scenes_dir or not os.path.isdir(scenes_dir):
        return {}
    if not dict_map:
        dict_map = category_seed_dict_map()
    unknown: dict[str, list[str]] = {}
    for scene_name, slugs in iter_scenes_category_slugs(scenes_dir).items():
        bad = validate_category_slugs(slugs, dict_map)
        if bad:
            unknown[scene_name] = bad
    return unknown
