"""Probe 历史行模板字段的确定性回填（P1 2026-12-19）。

只做能证明唯一的回填：probe task_id 尾部 ``-tpl-<token>``，在同 provider 的模板表里按
``template_id`` 前缀 ``tpl-<token>`` 匹配；唯一命中才写 template_id/template_name，
0 或多于 1 命中一律跳过并计数——不做模糊猜测。

用法（在控制面环境执行，默认 dry-run）：
    python -m src.domains.runtime.engine.sandbox_template_backfill [--apply]
"""
from __future__ import annotations

import re
from typing import Iterable, Sequence

_TASK_TPL_RE = re.compile(r"-tpl-([0-9A-Za-z]+)$")


def extract_tpl_token(task_id: str) -> str:
    m = _TASK_TPL_RE.search(str(task_id or "").strip())
    return m.group(1) if m else ""


def match_unique_template(templates: Sequence[tuple[str, str]], token: str) -> tuple[str, str] | None:
    """同 provider 模板表里按前缀唯一匹配；0/多义返回 None。"""
    token = str(token or "").strip()
    if not token:
        return None
    prefix = "tpl-" + token
    hits = [(str(tid), str(name or "")) for tid, name in templates
            if str(tid or "").startswith(prefix)]
    return hits[0] if len(hits) == 1 else None


def plan_backfill(rows: Iterable[tuple[str, str, str]],
                  templates_by_provider: dict[str, Sequence[tuple[str, str]]],
                  ) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """rows: (sandbox_id, provider_id, task_id)。

    返回 (plan, skipped)：plan = [(sandbox_id, template_id, template_name)]，
    skipped = [(sandbox_id, reason)]。
    """
    plan: list[tuple[str, str, str]] = []
    skipped: list[tuple[str, str]] = []
    for sandbox_id, provider_id, task_id in rows:
        token = extract_tpl_token(task_id)
        if not token:
            skipped.append((str(sandbox_id), "no_tpl_token"))
            continue
        hit = match_unique_template(
            templates_by_provider.get(str(provider_id or ""), ()), token)
        if hit is None:
            skipped.append((str(sandbox_id), "no_or_ambiguous_template_match"))
            continue
        plan.append((str(sandbox_id), hit[0], hit[1]))
    return plan, skipped


def main(argv=None) -> int:
    import argparse
    import json

    from src.kernel import db_registry

    ap = argparse.ArgumentParser(description="probe task template backfill (dry-run by default)")
    ap.add_argument("--apply", action="store_true", help="write unique matches (guarded per row)")
    args = ap.parse_args(argv)

    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT sandbox_id, provider_id, task_id FROM grape_t_cloud_sandboxes "
                  "WHERE task_id LIKE 'probe-worker-%' "
                  "AND (template_id IS NULL OR template_id='')")
        rows = [tuple(r) for r in c.fetchall()]

    # 模板表归 mgmt：只经 mgmt.public 取行，runtime 不直查 mgmt 表。
    from src.domains.contracts.sandbox_registry_contract import sandbox_templates_for_backfill

    templates_by_provider: dict[str, list[tuple[str, str]]] = {}
    for provider_id, template_id, name in sandbox_templates_for_backfill():
        templates_by_provider.setdefault(str(provider_id or ""), []).append(
            (str(template_id or ""), str(name or "")))

    plan, skipped = plan_backfill(rows, templates_by_provider)
    print(json.dumps({
        "candidates": len(rows), "planned": len(plan), "skipped": len(skipped),
        "skipped_detail": skipped[:50],
    }, ensure_ascii=False))
    for sandbox_id, template_id, template_name in plan:
        print(f"PLAN {sandbox_id} -> {template_id} | {template_name}")
    if args.apply:
        done = 0
        for sandbox_id, template_id, template_name in plan:
            with db_registry.cursor_for("runtime", write=True) as c:
                c.execute("UPDATE grape_t_cloud_sandboxes SET template_id=?, template_name=? "
                          "WHERE sandbox_id=? AND (template_id IS NULL OR template_id='')",
                          (template_id, template_name, sandbox_id))
                done += int(c.rowcount or 0)
        print(f"APPLIED {done}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())