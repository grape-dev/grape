#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from src.domains.runtime.vcs.git_repo_support import (
    _is_permanent_upstream_status,
    _upstream_log_key,
)

log = logging.getLogger("devops-bot")


def _parse_upstream_key(key: str) -> tuple[str, str, str, int] | None:
    text = str(key or "").strip()
    if text.count(":") < 2:
        return None
    prefix, _, status_text = text.rpartition(":")
    provider, _, scope = prefix.partition(":")
    if not provider or "/" not in scope:
        return None
    try:
        status_code = int(status_text)
    except (TypeError, ValueError):
        return None
    canonical = _upstream_log_key(provider, f"https://upstream.invalid/repos/{scope}", status_code)
    repo_key = canonical.rpartition(":")[0] if canonical == text else f"{provider}:{scope}"
    return provider, repo_key, scope, status_code


_SUMMARY_RE = re.compile(
    r"upstream error window summary\s+key=(?P<key>\S+)\s+folded=(?P<folded>\d+)\s+"
    r"permanent=(?P<permanent>True|False)\s+window=(?P<window>\d+)s"
)
_FIRST_RE = re.compile(
    r"permanent=(?P<permanent>True|False)\s+dedupe_key=(?P<key>\S+)"
)
_TS_RE = re.compile(r"(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:[.,]\d+)?")


def _parse_line_timestamp(line: str) -> tuple[float, str] | None:
    m = _TS_RE.search(line)
    if not m:
        return None
    raw_ts = m.group("ts").replace("T", " ")
    try:
        dt = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt.timestamp(), raw_ts


def _iter_log_files(paths: list[str], skipped: list[dict]) -> list[str]:
    files: list[str] = []
    for raw in paths:
        path = os.path.abspath(os.path.expanduser(str(raw)))
        if not path:
            continue
        if os.path.isdir(path):
            for root, _dirs, names in os.walk(path):
                for name in sorted(names):
                    if name.startswith("."):
                        continue
                    files.append(os.path.join(root, name))
        elif os.path.isfile(path):
            files.append(path)
        else:
            skipped.append({"domain": "log", "table": str(raw), "reason": "log_path_missing",
                            "error": f"path not found: {raw}"})
    return sorted(dict.fromkeys(files))


def _aggregate_logs(paths: list[str], window_seconds: int,
                    skipped: list[dict]) -> tuple[dict[str, dict], dict]:
    states: dict[str, dict] = {}
    counters = {"log_files": 0, "lines_scanned": 0, "summary_lines": 0, "first_error_lines": 0}

    def _record(key_text: str, folded: int, permanent_flag: bool, fold_adder: int) -> None:
        parsed = _parse_upstream_key(key_text)
        if parsed is None:
            return
        provider, repo_key, scope, status_code = parsed
        if not permanent_flag:
            return
        st = states.get(key_text)
        if st is None:
            st = {
                "key": key_text,
                "provider": provider,
                "repo_key": repo_key,
                "scope": scope,
                "status_code": status_code,
                "buckets": set(),
                "folded_total": 0,
                "timestamps": [],
            }
            states[key_text] = st
        st["folded_total"] += max(0, int(folded))
        st["_pending_add"] = st.get("_pending_add", 0) + max(0, int(fold_adder))

    for path in _iter_log_files(paths, skipped):
        try:
            stat = os.stat(path)
            base_ts = float(getattr(stat, "st_mtime", 0.0) or 0.0)
        except OSError:
            base_ts = 0.0
        counters["log_files"] += 1
        synthetic_slot = 0
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    counters["lines_scanned"] += 1
                    summary_m = _SUMMARY_RE.search(line)
                    first_m = None if summary_m else _FIRST_RE.search(line)
                    if not summary_m and not first_m:
                        continue
                    if summary_m:
                        key_text = summary_m.group("key")
                        folded = int(summary_m.group("folded"))
                        permanent_flag = summary_m.group("permanent") == "True"
                        kind = "summary"
                        fold_adder = 0
                    else:
                        key_text = first_m.group("key")
                        folded = 0
                        permanent_flag = first_m.group("permanent") == "True"
                        kind = "first"
                        fold_adder = 1
                    parsed_ts = _parse_line_timestamp(line)
                    if parsed_ts is not None:
                        ts_value, ts_text = parsed_ts
                    else:
                        synthetic_slot += 1
                        ts_value = base_ts + synthetic_slot * max(1, int(window_seconds))
                        ts_text = datetime.fromtimestamp(ts_value, tz=timezone.utc).isoformat()
                    bucket = int(ts_value // max(1, int(window_seconds)))
                    parsed = _parse_upstream_key(key_text)
                    if parsed is None:
                        continue
                    _record(key_text, folded, permanent_flag, fold_adder)
                    st = states.get(key_text)
                    if st is None:
                        continue
                    st["buckets"].add(bucket)
                    if len(st["timestamps"]) < 200:
                        st["timestamps"].append({"at": ts_text, "window_bucket": bucket, "kind": kind})
                    if kind == "summary":
                        counters["summary_lines"] += 1
                    else:
                        counters["first_error_lines"] += 1
        except Exception as exc:
            skipped.append({"domain": "log", "table": path, "reason": "log_read_failed",
                            "error": str(exc)[:200]})

    for st in states.values():
        st["folded_total"] += int(st.pop("_pending_add", 0))
        st["timestamps"].sort(key=lambda x: (x["window_bucket"], x["kind"]))
    return states, counters


def _consecutive_window_streak(buckets: set[int]) -> int:
    ordered = sorted(buckets)
    longest = 0
    current = 0
    previous = None
    for bucket in ordered:
        if previous is not None and bucket == previous + 1:
            current += 1
        else:
            current = 1
        if current > longest:
            longest = current
        previous = bucket
    return longest


def _sqlite_readonly_connection(db_path: str) -> sqlite3.Connection:
    path = os.path.abspath(os.path.expanduser(db_path))
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
    except Exception:
        pass
    return conn


@contextmanager
def _domain_cursor(domain: str, db_path: str):
    if db_path:
        conn = _sqlite_readonly_connection(db_path)
        try:
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return
    own_dsn = False
    try:
        from src.kernel import db_registry
        own_dsn = bool(db_registry.lib_enabled() and db_registry.dsn_of(domain))
    except Exception:
        own_dsn = False
    if own_dsn:
        from src.kernel import db_registry
        with db_registry.read_cursor_for(domain) as c:
            yield c
        return
    from src.kernel import session_manager
    conn = session_manager.new_readonly_connection()
    try:
        yield conn.cursor()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _is_missing_table_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in ("no such table", "unknown table", "doesn't exist",
                                           "1146", "no such column"))


def _load_domain_tables(domain: str, db_path: str, queries: dict[str, str],
                        skipped: list[dict]) -> tuple[dict[str, list[tuple]], set[str]]:
    rows: dict[str, list[tuple]] = {}
    available: set[str] = set()
    try:
        with _domain_cursor(domain, db_path) as c:
            for table, sql in queries.items():
                full = f"{domain}.{table}"
                try:
                    rows[table] = list(c.execute(sql).fetchall())
                    available.add(full)
                except Exception as exc:
                    skipped.append({
                        "domain": domain,
                        "table": table,
                        "reason": "missing_table" if _is_missing_table_error(exc) else "query_failed",
                        "error": str(exc)[:200],
                    })
    except Exception as exc:
        skipped.append({"domain": domain, "table": "*", "reason": "connection_failed",
                        "error": str(exc)[:200]})
    return rows, available


_MGMT_TABLES = {
    "autopilot_tasks": "SELECT id, COALESCE(name, ''), COALESCE(repo_key, ''), COALESCE(enabled, 0) FROM autopilot_tasks",
    "autopilot_subscriptions": "SELECT task_id, COALESCE(user_id, '') FROM autopilot_subscriptions",
    "managed_repos": "SELECT COALESCE(repo_key, '') FROM managed_repos",
    "user_repos": "SELECT user_id, COALESCE(repo_key, '') FROM user_repos",
}

_RUNTIME_TABLES = {
    "issue": "SELECT COALESCE(repo_key, ''), COUNT(*) FROM issue GROUP BY repo_key",
    "issue_state": "SELECT COALESCE(repo_key, ''), COUNT(*) FROM issue_state GROUP BY repo_key",
    "events": "SELECT COALESCE(repo_key, ''), COUNT(*) FROM events GROUP BY repo_key",
    "agent_tasks": "SELECT COALESCE(repo_key, ''), COUNT(*) FROM agent_tasks GROUP BY repo_key",
}


def _build_indexes(mgmt_rows: dict[str, list[tuple]], rt_rows: dict[str, list[tuple]]) -> dict[str, Any]:
    tasks_by_repo: dict[str, list[dict]] = defaultdict(list)
    for task_id, name, repo_key, enabled in mgmt_rows.get("autopilot_tasks", []):
        tasks_by_repo[str(repo_key or "")].append({
            "task_id": task_id,
            "name": name,
            "enabled": bool(int(enabled or 0)),
        })
    subs_by_task: dict[Any, list[str]] = defaultdict(list)
    for task_id, user_id in mgmt_rows.get("autopilot_subscriptions", []):
        subs_by_task[task_id].append(str(user_id or ""))
    managed: set[str] = set()
    managed_bare: dict[str, set[str]] = defaultdict(set)
    for (repo_key,) in mgmt_rows.get("managed_repos", []):
        key = str(repo_key or "")
        managed.add(key)
        if ":" in key:
            provider, _, bare = key.partition(":")
            managed_bare[bare].add(provider)
    user_repos_by_key: dict[str, list[str]] = defaultdict(list)
    for user_id, repo_key in mgmt_rows.get("user_repos", []):
        user_repos_by_key[str(repo_key or "")].append(str(user_id or ""))
    runtime_counts: dict[str, dict[str, int]] = defaultdict(dict)
    for table in ("issue", "issue_state", "events", "agent_tasks"):
        for repo_key, cnt in rt_rows.get(table, []):
            runtime_counts[str(repo_key or "")][table] = int(cnt or 0)
    return {
        "tasks_by_repo": tasks_by_repo,
        "subs_by_task": subs_by_task,
        "managed": managed,
        "managed_bare": managed_bare,
        "user_repos_by_key": user_repos_by_key,
        "runtime_counts": runtime_counts,
    }


_RECOMMENDATIONS = {
    "residual_subscription": "disable subscription or remove autopilot tasks for {repo_key}",
    "subscription_without_managed_repo": "register managed_repos or disable subscription for {repo_key}",
    "stale_binding": "disable stale subscription or rebind provider for {repo_key}",
    "no_subscription_retrying": "disable residual retry source or rebind provider for {repo_key}",
    "unmanaged_binding": "register managed_repos or unlink issue binding for {repo_key}",
    "disabled_subscription_retrying": "confirm disabled autopilot tasks are not dispatched for {repo_key}",
    "provider_mismatch": "rebind provider to {alt_provider} for {repo_key}",
}


def _classify_item(st: dict, indexes: dict[str, Any], available: set[str]) -> dict:
    repo_key = st["repo_key"]
    tasks = list(indexes["tasks_by_repo"].get(repo_key, []))
    for task in tasks:
        subscribers = list(indexes["subs_by_task"].get(task["task_id"], []))
        task["subscriber_count"] = len(subscribers)
        task["subscribers"] = subscribers
    tasks_known = "mgmt.autopilot_tasks" in available
    managed_known = "mgmt.managed_repos" in available
    user_repos_known = "mgmt.user_repos" in available
    runtime_known = any(f"runtime.{t}" in available for t in ("issue", "issue_state", "events", "agent_tasks"))
    managed = repo_key in indexes["managed"]
    user_repos = list(indexes["user_repos_by_key"].get(repo_key, []))
    counts = indexes["runtime_counts"].get(repo_key, {})
    issue_bindings = {
        "issues": int(counts.get("issue", 0)),
        "issue_states": int(counts.get("issue_state", 0)),
        "events": int(counts.get("events", 0)),
        "agent_tasks": int(counts.get("agent_tasks", 0)),
        "user_repos": len(user_repos),
        "managed_repo": bool(managed) if managed_known else None,
    }
    has_binding = any(int(counts.get(t, 0)) > 0 for t in ("issue", "issue_state", "events", "agent_tasks"))
    has_subscription = bool(tasks)
    enabled_tasks = [t for t in tasks if t.get("enabled")]

    inconsistencies: list[str] = []
    alt_providers: list[str] = []
    if managed_known and not managed and ":" in repo_key:
        _provider, _, bare = repo_key.partition(":")
        alt_providers = sorted(p for p in indexes["managed_bare"].get(bare, set()) if p != _provider)

    if alt_providers:
        inconsistencies.append("provider_mismatch")

    if (tasks_known and has_subscription and managed_known and not managed
            and user_repos_known and not user_repos and runtime_known and not has_binding):
        inconsistencies.append("residual_subscription")

    if tasks_known and has_subscription and managed_known and not managed:
        inconsistencies.append("subscription_without_managed_repo")

    if runtime_known and has_binding and managed_known and not managed:
        inconsistencies.append("unmanaged_binding")

    if runtime_known and has_binding and tasks_known and not has_subscription:
        inconsistencies.append("stale_binding")

    if (tasks_known and not has_subscription and runtime_known and not has_binding
            and managed_known and not managed):
        inconsistencies.append("no_subscription_retrying")

    if tasks_known and has_subscription and not enabled_tasks:
        inconsistencies.append("disabled_subscription_retrying")

    recommendations: list[str] = []
    for code in inconsistencies:
        template = _RECOMMENDATIONS.get(code, "")
        if not template:
            continue
        alt = alt_providers[0] if code == "provider_mismatch" and alt_providers else ""
        rec = template.format(repo_key=repo_key, alt_provider=alt)
        if rec not in recommendations:
            recommendations.append(rec)

    return {
        "repo_key": repo_key,
        "provider": st["provider"],
        "status_code": st["status_code"],
        "folded_windows": len(st["buckets"]),
        "consecutive_windows": st["_consecutive_windows"],
        "folded_total": st["folded_total"],
        "permanent": True,
        "window_timestamps": st["timestamps"],
        "subscriptions": tasks,
        "issue_bindings": issue_bindings,
        "inconsistencies": inconsistencies,
        "recommendations": recommendations,
        "inconsistent": bool(inconsistencies),
    }


def inspect(paths: list[str], window_seconds: int = 60, consecutive_windows: int = 3,
            db_path: str = "") -> dict:
    skipped: list[dict] = []
    states, counters = _aggregate_logs(paths, window_seconds, skipped)

    mgmt_rows, mgmt_available = _load_domain_tables("mgmt", db_path, _MGMT_TABLES, skipped)
    rt_rows, rt_available = _load_domain_tables("runtime", db_path, _RUNTIME_TABLES, skipped)
    available = mgmt_available | rt_available
    indexes = _build_indexes(mgmt_rows, rt_rows)

    selected: list[dict] = []
    permanent_keys = 0
    for st in states.values():
        if not _is_permanent_upstream_status(st["status_code"]):
            continue
        permanent_keys += 1
        streak = _consecutive_window_streak(st["buckets"])
        st["_consecutive_windows"] = streak
        if streak >= max(1, int(consecutive_windows)):
            selected.append(st)

    items = [_classify_item(st, indexes, available) for st in selected]
    items.sort(key=lambda item: (item["repo_key"], int(item["status_code"])))
    inconsistent = sum(1 for item in items if item["inconsistent"])

    summary = {
        "log_files": counters["log_files"],
        "lines_scanned": counters["lines_scanned"],
        "summary_lines": counters["summary_lines"],
        "first_error_lines": counters["first_error_lines"],
        "keys_seen": len(states),
        "keys_permanent": permanent_keys,
        "keys_selected": len(items),
        "keys": len(items),
        "inconsistent": inconsistent,
        "consistent": len(items) - inconsistent,
        "skipped": len(skipped),
    }
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_seconds": max(1, int(window_seconds)),
        "consecutive_windows": max(1, int(consecutive_windows)),
        "summary": summary,
        "items": items,
        "skipped": skipped,
    }
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect repo_key subscription and issue binding consistency (read-only)")
    parser.add_argument("paths", nargs="*", help="日志文件或目录")
    parser.add_argument("--log", action="append", default=[], help="日志文件或目录（可重复）")
    parser.add_argument("--window-seconds", type=int, default=60, help="日志窗口秒数，默认 60")
    parser.add_argument("--consecutive-windows", "--threshold", "-n", dest="consecutive_windows",
                        type=int, default=3, help="连续窗口阈值 N，默认 3")
    parser.add_argument("--json", action="store_true", help="输出 JSON 到 stdout")
    parser.add_argument("--output", default="", help="写入 JSON 文件路径")
    parser.add_argument("--fail-on-inconsistent", action="store_true",
                        help="存在不一致项时返回退出码 1（仍只读）")
    parser.add_argument("--db-path", default="", help="指定只读 SQLite 数据库文件路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log_paths = list(args.paths or []) + list(args.log or [])
    result = inspect(log_paths, window_seconds=args.window_seconds,
                     consecutive_windows=args.consecutive_windows, db_path=args.db_path)
    summary = result["summary"]
    log.warning("repo subscription binding consistency summary: keys=%d inconsistent=%d",
                summary["keys"], summary["inconsistent"])

    if args.output:
        out_path = os.path.abspath(os.path.expanduser(args.output))
        parent = os.path.dirname(out_path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2, sort_keys=True)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    elif not args.output:
        print(f"keys={summary['keys']} inconsistent={summary['inconsistent']} "
              f"skipped={summary['skipped']} log_files={summary['log_files']}")
        for item in result["items"]:
            print(json.dumps(item, ensure_ascii=False, sort_keys=True))
        for entry in result["skipped"]:
            print("SKIP " + json.dumps(entry, ensure_ascii=False, sort_keys=True))

    if args.fail_on_inconsistent and summary["inconsistent"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())