"""历史/批量反馈 issue_url 回填（Issue #7527）。

背景：批量汇总转单把 `issue_number` 写进反馈行时，目标仓可能不是反馈行自身的
`repo_key`（来源仓）。因此回填不能一律拿行内 `repo_key` 拼 URL，否则会把批量单
链接到来源仓的同号 Issue 上。本模块只按显式映射回填：

- `issue_repo_map`：`{issue_number: repo_key}`，把同号批次统一映射到目标仓；
- `feedback_map`：`{feedback_id: (repo_key, issue_number)}`，逐条指定目标单；
  以 fid 指定的行按 id 单独读取，即使该行尚无 `issue_number` 也能回填；
- 没有映射的行不猜测，原样列入 `unmapped` 供人工确认。

默认只生成计划（dry-run）；写库由调用方显式调用 apply，且 SQL 守卫
`issue_url=''`，不会覆盖已有链接。
"""
from __future__ import annotations

from src.domains.mgmt import public as _mgmt_public


def _split_ref(value) -> tuple:
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return str(value[0] or ""), str(value[1] or "").lstrip("#")
    raw = str(value or "").strip()
    if "#" in raw:
        repo_key, number = raw.rsplit("#", 1)
        return repo_key.strip(), number.strip().lstrip("#")
    return raw, ""


def _target_for(row_id, issue_number, issue_repo_map, feedback_map):
    if feedback_map and (str(row_id) in feedback_map or row_id in feedback_map):
        value = feedback_map.get(str(row_id), feedback_map.get(row_id))
        repo_key, num = _split_ref(value)
        return repo_key, (num or str(issue_number or ""))
    if issue_repo_map and (str(issue_number) in issue_repo_map or issue_number in issue_repo_map):
        repo_key = issue_repo_map.get(str(issue_number), issue_repo_map.get(issue_number))
        return str(repo_key or ""), str(issue_number or "")
    return "", ""


def _rows_for_feedback_map(rows: list, feedback_map) -> None:
    """补齐 `feedback_map` 指定的行：无单号的历史行不在批量查询内，按 id 读取。"""
    seen = {row[0] for row in rows}
    for raw_id in feedback_map or {}:
        try:
            fid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if fid in seen:
            continue
        row = _mgmt_public.read_one_any(
            "feedback_issue_url_backfill_row_by_id", (fid,))
        if row:
            rows.append(tuple(row))
            seen.add(fid)


def plan_feedback_issue_url_backfill(issue_repo_map=None, feedback_map=None) -> dict:
    """按显式映射生成回填计划（不写库）；无单号行由 `feedback_map` 按 fid 取到。"""
    rows = [tuple(r) for r in
            _mgmt_public.read_all_any("feedback_issue_url_backfill_rows", ())]
    _rows_for_feedback_map(rows, feedback_map)
    items, unmapped, invalid = [], [], []
    for rid, repo_key, issue_number, issue_url in rows:
        target_repo, target_num = _target_for(
            rid, issue_number, issue_repo_map or {}, feedback_map or {})
        if not (target_repo and target_num):
            unmapped.append({
                "id": rid, "repo_key": repo_key or "",
                "issue_number": issue_number or "", "issue_url": issue_url or "",
            })
            continue
        url = _mgmt_public.repo_issue_url(target_repo, target_num)
        if not url:
            invalid.append({
                "id": rid, "target_repo_key": target_repo,
                "issue_number": target_num, "reason": "repo_issue_url_unresolved",
            })
            continue
        if str(issue_number or "") == str(target_num) and (issue_url or "") == url:
            continue
        items.append({
            "id": rid, "repo_key": repo_key or "",
            "old_issue_number": issue_number or "",
            "issue_number": str(target_num),
            "old_issue_url": issue_url or "",
            "issue_url": url,
            "target_repo_key": target_repo,
        })
    return {
        "scanned": len(rows),
        "planned": len(items),
        "items": items,
        "unmapped": unmapped,
        "invalid": invalid,
    }


def apply_feedback_issue_url_backfill(items: list) -> int:
    """按计划写库；返回实际更新行数（已有链接的行由 SQL 守卫跳过）。"""
    done = 0
    for item in items or []:
        done += int(_mgmt_public.exec_any(
            "feedback_set_issue_url_locked",
            (item["issue_url"], str(item["issue_number"]), item["id"])) or 0)
    return done
