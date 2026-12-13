#!/usr/bin/env python3
"""存量 PR 终裁评论幂等回填（Issue #6584）。

数据源：pipeline 的 QA 事件（events.agent_type='qa'），按 ``PR + 被审 head``
取最新一条结论；合并 head 优先取同仓同 PR 的 ``pull_request_merged`` 事件，
回退 PR 详情。终裁评论正文由 ``pipeline.verdict_comment`` 统一构造，幂等键
（PR + reviewed_head + merge_head）写在正文纯文本标记行，重复 apply 不重复发。

用法：
    python3 scripts/backfill_pr_verdict_comments.py --dry-run
    python3 scripts/backfill_pr_verdict_comments.py --apply
    python3 scripts/backfill_pr_verdict_comments.py --apply --repo gitcode:owner/repo
    python3 scripts/backfill_pr_verdict_comments.py --dry-run --json --limit 20

默认 dry-run；``--dry-run`` 与 ``--apply`` 互斥。每条输出一行结果：
``[SKIP|WOULD_POST|POSTED|FAIL]`` + PR/head/verdict + 原因。
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.pipeline.verdict_comment import (  # noqa: E402
    build_verdict_body, has_verdict_marker, resolve_merge_heads, verdict_from_qa,
)

_QA_OK_STATUSES = ("completed", "success", "succeeded")


def _json_obj(raw):
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _pr_number(payload: dict) -> str:
    payload = payload if isinstance(payload, dict) else {}
    for key in ("pr_number", "_pr_sub_pr_number"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip().lstrip("#")
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    pr_obj = pr_obj if isinstance(pr_obj, dict) else {}
    for key in ("number", "iid", "id"):
        value = pr_obj.get(key)
        if value is not None and str(value).strip():
            return str(value).strip().lstrip("#")
    obj = payload.get("object_attributes") or {}
    if isinstance(obj, dict):
        value = obj.get("iid") or obj.get("number")
        if value is not None and str(value).strip():
            return str(value).strip().lstrip("#")
    return ""


def _qa_candidates(repo: str = ""):
    """最新 QA 事件按 (repo, PR, reviewed_head) 去重，返回候选列表。"""
    sql = ("SELECT seq, repo_key, payload, result, status FROM events "
           "WHERE agent_type='qa' AND status IN (?,?,?)")
    params = list(_QA_OK_STATUSES)
    if repo:
        sql += " AND repo_key=?"
        params.append(repo)
    try:
        with db_lock:
            rows = db.cursor().execute(sql + " ORDER BY seq", params).fetchall()
    except Exception as exc:  # noqa: BLE001 - 空库/未初始化库按零候选处理
        print(f"WARN events query failed ({exc}); treat as zero candidates")
        return []
    latest: dict[tuple, dict] = {}
    for seq, repo_key, payload_raw, result, status in rows:
        payload = _json_obj(payload_raw)
        pr_number = _pr_number(payload)
        if not pr_number:
            continue
        reviewed_head, _ = resolve_merge_heads(payload)
        key = (repo_key, pr_number, reviewed_head)
        if key not in latest or int(seq) > int(latest[key]["seq"]):
            latest[key] = {"seq": int(seq), "repo_key": repo_key,
                           "pr_number": pr_number, "reviewed_head": reviewed_head,
                           "result": result or "", "status": status or "",
                           "payload": payload}
    return sorted(latest.values(), key=lambda item: item["seq"])


def _merge_head_for(repo_key: str, pr_number: str, payload: dict) -> str:
    """合并 head 优先取自同 PR 的 merged 事件，回退当前事件 payload/PR 详情。"""
    try:
        with db_lock:
            rows = db.cursor().execute(
                "SELECT seq, payload FROM events WHERE repo_key=? "
                "AND event_type='pull_request_merged' ORDER BY seq DESC LIMIT 200",
                (repo_key,)).fetchall()
        for _seq, payload_raw in rows:
            candidate = _json_obj(payload_raw)
            if _pr_number(candidate) == str(pr_number):
                _, merge_head = resolve_merge_heads(candidate)
                if merge_head:
                    return merge_head
    except Exception as exc:  # noqa: BLE001 - 读库失败仍可回退 PR 详情
        print(f"WARN merged-event lookup failed {repo_key}#{pr_number}: {exc}")
    _, merge_head = resolve_merge_heads(payload)
    if merge_head:
        return merge_head
    try:
        from src.domains.runtime.vcs.api_client import create_client
        client = create_client(repo_key)
        detail = client.get_pr(int(pr_number))
        if isinstance(detail, dict) and "error" not in detail:
            return str(detail.get("merge_commit_sha")
                       or detail.get("merge_sha") or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"WARN PR detail lookup failed {repo_key}#{pr_number}: {exc}")
    return ""


def _structured(result: str):
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        parsed = parse_agent_output_json(result)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return _json_obj(result) or None


def _list_bodies(client, pr_number: int) -> list:
    try:
        comments = client.list_pr_comments(int(pr_number))
        return [str(item.get("body") or "") for item in comments
                if isinstance(item, dict)]
    except Exception:
        return []


def _post_comment(client, pr_number: int, body: str) -> dict:
    """按平台卡派生 PR 评论写入路径（与 pipeline 回帖同口径）。"""
    card = client._platform_card()
    if card is None:
        return {"error": "no_platform_card"}
    if card.dialect == "gitlab":
        path = f"/projects/{client._project_path}/merge_requests/{pr_number}/notes"
    elif card.api_auth == "query_token":
        path = f"/repos/{client.owner}/{client.repo}/pulls/{pr_number}/comments"
    else:
        path = f"/repos/{client.owner}/{client.repo}/issues/{pr_number}/comments"
    return client._request("POST", path, {"body": body})


def _comment_id(resp) -> str:
    if not isinstance(resp, dict):
        return ""
    for key in ("note_id", "id", "comment_id"):
        value = resp.get(key)
        if value is not None and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    return ""


def _readback_hit(client, pr_number: int, reviewed_head: str, merge_head: str) -> bool:
    """写后同通道回读：终裁标记出现在列表里才算落库（与 create 回读同一判据）。

    回填本身就是在修「上游 2xx 假成功」，不能再次只凭响应 id 当成功。
    """
    return any(has_verdict_marker(body, pr_number, reviewed_head, merge_head)
               for body in _list_bodies(client, pr_number))


def _print_result(item: dict, outcome: str, detail: str, json_out: bool):
    if json_out:
        print(json.dumps({**item, "outcome": outcome, "detail": detail},
                         ensure_ascii=False))
        return
    print(f"[{outcome}] {item['repo_key']}#{item['pr_number']} "
          f"reviewed_head={item['reviewed_head'] or '-'} "
          f"merge_head={item['merge_head'] or '-'} "
          f"verdict={item['verdict']} {detail}".rstrip())


def run(apply: bool, repo: str = "", limit: int = 0, json_out: bool = False) -> int:
    candidates = _qa_candidates(repo)
    if limit and limit > 0:
        candidates = candidates[:limit]
    posted = skipped = failed = 0
    for base in candidates:
        item = dict(base)
        item["merge_head"] = _merge_head_for(item["repo_key"], item["pr_number"],
                                             item["payload"])
        item["verdict"] = verdict_from_qa(item["status"], item["result"],
                                          _structured(item["result"]))
        if not item["reviewed_head"] or not item["merge_head"]:
            failed += 1
            _print_result(item, "FAIL", "缺少 reviewed_head/merge_head，无法幂等回填",
                          json_out)
            continue
        try:
            from src.kernel.token_service import get_bot_identity_token
            token = get_bot_identity_token(item["repo_key"]) or ""
        except Exception as exc:  # noqa: BLE001
            token = ""
            item["token_error"] = str(exc)
        if not token:
            failed += 1
            _print_result(item, "FAIL", "无 bot 身份 token，跳过（未写入）", json_out)
            continue
        from src.domains.runtime.vcs.api_client import create_client
        client = create_client(item["repo_key"], token)
        bodies = _list_bodies(client, int(item["pr_number"]))
        if any(has_verdict_marker(body, item["pr_number"],
                                 item["reviewed_head"], item["merge_head"])
               for body in bodies):
            skipped += 1
            _print_result(item, "SKIP", "同 PR+head 终裁评论已存在", json_out)
            continue
        if not apply:
            _print_result(item, "WOULD_POST", "dry-run，未写入", json_out)
            continue
        body = build_verdict_body(item["pr_number"], item["verdict"],
                                  item["reviewed_head"], item["merge_head"])
        try:
            resp = _post_comment(client, int(item["pr_number"]), body)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            _print_result(item, "FAIL", f"写入异常：{exc}", json_out)
            continue
        comment_id = _comment_id(resp)
        if not comment_id:
            failed += 1
            _print_result(item, "FAIL",
                          f"写入响应无评论 id：{str(resp)[:200]}", json_out)
            continue
        if not _readback_hit(client, int(item["pr_number"]),
                             item["reviewed_head"], item["merge_head"]):
            failed += 1
            _print_result(item, "FAIL",
                          f"写入返回 id={comment_id} 但列表回读不到该终裁评论",
                          json_out)
            continue
        posted += 1
        _print_result(item, "POSTED", f"comment_id={comment_id}", json_out)
    if not json_out:
        print(f"summary: candidates={len(candidates)} posted={posted} "
              f"skipped={skipped} failed={failed} apply={apply}")
    return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="存量 PR 终裁评论幂等回填（Issue #6584）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="只列计划，不写入（默认）")
    group.add_argument("--apply", action="store_true", help="实际写入终裁评论")
    parser.add_argument("--repo", default="", help="限定仓库 repo_key（如 gitcode:owner/repo）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理条数（0=全部）")
    parser.add_argument("--json", action="store_true", dest="json_out",
                        help="逐条输出 JSON")
    args = parser.parse_args()
    return run(apply=args.apply, repo=args.repo, limit=args.limit,
               json_out=args.json_out)


if __name__ == "__main__":
    sys.exit(main())