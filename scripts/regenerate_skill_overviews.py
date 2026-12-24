#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SCOPES = ("official", "repo", "user")


def _text(value) -> str:
    return "" if value is None else str(value)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def candidate_from_row(row) -> dict:
    if isinstance(row, dict):
        return {
            "id": _int(row.get("id")),
            "skill_name": _text(row.get("skill_name")),
            "scope": _text(row.get("scope")),
            "owner_id": _text(row.get("owner_id")),
            "description": _text(row.get("description")),
            "summary": _text(row.get("summary")),
            "intro_override": _text(row.get("intro_override")),
            "tags": _text(row.get("tags")),
            "custom_vars": _text(row.get("custom_vars")),
            "cat_l1_id": _int(row.get("cat_l1_id")),
            "cat_l2_id": _int(row.get("cat_l2_id")),
            "agent_type": _text(row.get("agent_type")),
            "skill_path": _text(row.get("skill_path")),
        }
    return {
        "id": _int(row[0]),
        "skill_name": _text(row[1]),
        "scope": _text(row[2]),
        "owner_id": _text(row[3]),
        "description": _text(row[4]),
        "summary": _text(row[5]),
        "intro_override": _text(row[6]),
        "tags": _text(row[7]),
        "custom_vars": _text(row[8]),
        "cat_l1_id": _int(row[9]),
        "cat_l2_id": _int(row[10]),
        "agent_type": _text(row[11]),
        "skill_path": _text(row[12]),
    }


def select_candidates(rows, *, scope: str = "all", only=None, limit=None) -> list[dict]:
    candidates = [candidate_from_row(r) for r in rows or []]
    if scope and scope != "all":
        candidates = [c for c in candidates if c["scope"] == scope]
    if only:
        tokens = {t.strip() for t in str(only).split(",") if t.strip()}
        candidates = [c for c in candidates
                      if str(c["id"]) in tokens or c["skill_name"] in tokens]
    if limit:
        candidates = candidates[:int(limit)]
    return candidates


def read_skill_content(candidate: dict) -> str:
    from src.domains.runtime.public import get_skill_storage, skill_md_content

    storage = get_skill_storage()
    object_key = ""
    if storage is not None:
        from src.domains.mgmt.user.db import get_skill_object_key
        object_key = get_skill_object_key(candidate["id"])
        if object_key:
            content = skill_md_content(object_key, candidate["skill_name"])
            if content is not None:
                return content
    if candidate.get("scope") != "official":
        if storage is None:
            raise RuntimeError("OBS 存储未启用，无法读取技能正文")
        raise RuntimeError(f"OBS 对象缺失：{object_key or '(无对象键)'}")

    from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
    path = resolve_official_skill_path(candidate["skill_name"])
    if not path:
        skill_path = candidate.get("skill_path") or candidate["skill_name"]
        parts = skill_path.split("/")
        if len(parts) >= 3:
            path = os.path.join(SKILLS_DIR, parts[0], parts[-1], "SKILL.md")
        else:
            path = os.path.join(SKILLS_DIR, skill_path, "SKILL.md")
    if not os.path.isfile(path):
        raise RuntimeError(f"官方技能 SKILL.md 不存在：{path}")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def load_category_tree() -> list:
    from src.domains.mgmt.user.db import list_category_tree
    return list_category_tree("skill") or []


def generate_overview(content: str, cat_tree=None, *, llm_chat=None) -> dict:
    from src.domains.mgmt.routes.skills import generate_skill_meta
    if cat_tree is None:
        cat_tree = load_category_tree()
    meta, _fill_meta = generate_skill_meta(content, cat_tree, llm_chat=llm_chat)
    return meta


def build_fields(meta: dict) -> dict:
    from src.domains.mgmt.routes.skills import (
        _clean_custom_vars, _require_skill_summary, SKILL_MAX_TAGS)
    from src.kernel.tags import encode_tags

    summary = _require_skill_summary(str(meta.get("summary") or ""))
    description = str(meta.get("description") or "")
    intro = meta.get("intro") if isinstance(meta.get("intro"), dict) else {}
    custom_vars = _clean_custom_vars(meta.get("custom_vars"))
    return {
        "summary": summary,
        "description": description,
        "intro_override": json.dumps(intro, ensure_ascii=False),
        "tags": encode_tags(meta.get("tags"), limit=SKILL_MAX_TAGS),
        "custom_vars": json.dumps(custom_vars, ensure_ascii=False),
        "cat_l1_id": _int(meta.get("cat_l1_id")),
        "cat_l2_id": _int(meta.get("cat_l2_id")),
    }


def _parse_json(raw: str, default):
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def plan_update(candidate: dict, fields: dict) -> tuple[list[str], dict]:
    from src.kernel.tags import parse_tags
    from src.domains.mgmt.routes.skills import SKILL_MAX_TAGS

    current_names = [t["name"] for t in parse_tags(candidate["tags"], limit=SKILL_MAX_TAGS)]
    next_names = [t["name"] for t in parse_tags(fields["tags"], limit=SKILL_MAX_TAGS)]
    changed: list[str] = []
    values: dict[str, object] = {}

    def choose(field: str, equal: bool, generated, current) -> None:
        values[field] = current if equal else generated
        if not equal:
            changed.append(field)

    choose("description", fields["description"] == candidate["description"],
           fields["description"], candidate["description"])
    choose("summary", fields["summary"] == candidate["summary"],
           fields["summary"], candidate["summary"])
    choose("cat_l1_id", fields["cat_l1_id"] == candidate["cat_l1_id"],
           fields["cat_l1_id"], candidate["cat_l1_id"])
    choose("cat_l2_id", fields["cat_l2_id"] == candidate["cat_l2_id"],
           fields["cat_l2_id"], candidate["cat_l2_id"])
    choose("tags", current_names == next_names, fields["tags"], candidate["tags"])
    choose("intro_override",
           _parse_json(candidate["intro_override"], {}) == _parse_json(fields["intro_override"], {}),
           fields["intro_override"], candidate["intro_override"])
    choose("custom_vars",
           _parse_json(candidate["custom_vars"], []) == _parse_json(fields["custom_vars"], []),
           fields["custom_vars"], candidate["custom_vars"])
    return changed, values


def _read_candidates() -> list:
    from src.domains.runtime.public import read_all_any
    return read_all_any("skill_overview_candidates")


def _exec_update(values: dict, skill_id: int) -> None:
    from src.domains.runtime.public import exec_any
    exec_any("skill_overview_update", (
        values["description"], values["summary"], values["cat_l1_id"], values["cat_l2_id"],
        values["tags"], values["intro_override"], values["custom_vars"], int(skill_id)))


def _audit_update(candidate: dict, changed: list[str]) -> None:
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit(
        "skill_meta_patched",
        user_id="",
        operator_id="batch_regenerate",
        detail={"skill_id": candidate["id"], "fields": sorted(changed),
                "source": "batch_regenerate"})


def run(*, apply: bool = False, scope: str = "all", only=None, limit=None,
        read_candidates=None, load_content=None, generate=None,
        exec_update=None, audit=None, cat_tree=None) -> dict:
    read_candidates = read_candidates or _read_candidates
    load_content = load_content or read_skill_content
    generate = generate or (lambda content, tree: generate_overview(content, tree))
    exec_update = exec_update or _exec_update
    audit = audit or _audit_update

    report = {
        "mode": "apply" if apply else "dry-run",
        "scope": scope,
        "only": only,
        "limit": limit,
        "candidates": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped_empty": 0,
        "failed": 0,
        "changes": [],
        "failures": [],
        "aborted": "",
    }

    if cat_tree is None:
        try:
            cat_tree = load_category_tree()
        except Exception as exc:
            report["aborted"] = f"category_tree_unavailable: {exc}"
            return report
        if apply and not cat_tree:
            report["aborted"] = "category_tree_empty: 分类树为空，--apply 中止（会清零既有分类）"
            return report

    candidates = select_candidates(read_candidates(), scope=scope, only=only, limit=limit)
    report["candidates"] = len(candidates)
    for candidate in candidates:
        sid = candidate["id"]
        name = candidate["skill_name"]
        try:
            content = load_content(candidate) or ""
        except Exception as exc:
            report["failed"] += 1
            report["failures"].append({"id": sid, "skill_name": name, "scope": candidate["scope"],
                                       "reason": f"read_failed: {exc}"})
            continue
        if not content.strip():
            report["skipped_empty"] += 1
            continue
        try:
            meta = generate(content, cat_tree)
            if not meta:
                raise ValueError("模型未返回有效字段")
            fields = build_fields(meta)
            changed, values = plan_update(candidate, fields)
        except Exception as exc:
            report["failed"] += 1
            report["failures"].append({"id": sid, "skill_name": name, "scope": candidate["scope"],
                                       "reason": f"generate_failed: {exc}"})
            continue
        if not changed:
            report["unchanged"] += 1
            continue
        entry = {"id": sid, "skill_name": name, "scope": candidate["scope"],
                 "changed_fields": sorted(changed),
                 "before": {k: candidate[k] for k in changed},
                 "after": {k: fields[k] for k in changed}}
        report["changes"].append(entry)
        if not apply:
            continue
        try:
            exec_update(values, sid)
            audit(candidate, changed)
        except Exception as exc:
            report["failed"] += 1
            report["failures"].append({"id": sid, "skill_name": name, "scope": candidate["scope"],
                                       "reason": f"write_failed: {exc}"})
            continue
        report["updated"] += 1
    return report


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("必须为正整数")
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="批量重新生成技能市场概览信息")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    parser.add_argument("--scope", choices=(*SCOPES, "all"), default="all",
                        help="技能 scope（默认 all）")
    parser.add_argument("--only", default="", help="仅处理指定技能：逗号分隔的 id 或技能名")
    parser.add_argument("--limit", type=_positive_int, default=None, help="最多处理多少个技能")
    parser.add_argument("--report", default="", help="把结构化报告写入该 JSON 文件")
    args = parser.parse_args(argv)

    report = run(apply=args.apply, scope=args.scope, only=args.only, limit=args.limit)
    print(f"mode={report['mode']} scope={report['scope']} candidates={report['candidates']} "
          f"updated={report['updated']} unchanged={report['unchanged']} "
          f"skipped_empty={report['skipped_empty']} failed={report['failed']}")
    for entry in report["changes"]:
        print(f"  - {entry['id']} {entry['skill_name']} [{entry['scope']}] "
              f"changed={','.join(entry['changed_fields'])}")
    for failure in report["failures"]:
        print(f"  ! {failure['id']} {failure['skill_name']} [{failure['scope']}] {failure['reason']}")
    if report["aborted"]:
        print(f"  ABORTED: {report['aborted']}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"report written: {args.report}")
    return 1 if report["failed"] or report["aborted"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
