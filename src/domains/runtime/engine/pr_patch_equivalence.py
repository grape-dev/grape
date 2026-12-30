"""Exact Git object inter-round PR delta and exact-tree detection.

Uses ``git diff --raw -z --no-abbrev --no-renames --ignore-submodules=none``
with ``binary=True`` to compute rebase-noise-free inter-round file deltas and
identify ``same_base_exact_tree`` matches (identical merge-base, target base
commit, and HEAD tree OID) without text-diff parsing or static AST heuristics.

This module is read-only and never cancels or skips QA dispatch on its own.
"""
from __future__ import annotations

import re
import subprocess
import time

from src.domains.runtime.engine import repogit
from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.qa_delta_limits import qa_delta_git_timeout_s, qa_delta_int_limit
from src.kernel.qa_delta_metrics import observe_evaluate

_COMMIT_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


class _SnapshotAbort(Exception):
    pass


def _remaining(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise _SnapshotAbort("timeout")
    return rem


def _git_bin(repo_dir: str, args: list[str], deadline: float):
    res = repogit._run_git(
        ["-c", "core.quotepath=false", "-C", repo_dir, *args],
        timeout=_remaining(deadline),
        binary=True,
    )
    if res is not None and res.returncode == repogit._GIT_TIMEOUT_RETURN_CODE:
        raise _SnapshotAbort("timeout")
    return res


def _resolve_commit(repo_dir: str, ref: str, deadline: float) -> str:
    raw = str(ref or "").strip()
    if not _COMMIT_HEX_RE.fullmatch(raw):
        return ""
    r = _git_bin(repo_dir, ["rev-parse", "--verify", f"{raw}^{{commit}}"], deadline)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or b"").decode("ascii", errors="ignore").strip().lower()


def _resolve_tree(repo_dir: str, commit_oid: str, deadline: float) -> str:
    r = _git_bin(repo_dir, ["rev-parse", "--verify", f"{commit_oid}^{{tree}}"], deadline)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or b"").decode("ascii", errors="ignore").strip().lower()


def _merge_base(repo_dir: str, base_oid: str, head_oid: str, deadline: float) -> str:
    r = _git_bin(repo_dir, ["merge-base", base_oid, head_oid], deadline)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or b"").decode("ascii", errors="ignore").strip().lower()


def _parse_raw_diff_z(data: bytes) -> dict[str, tuple[str, str, str, str, str]] | None:
    if not data:
        return {}
    parts = data.split(b"\x00")
    if parts and parts[-1] == b"":
        parts.pop()
    if len(parts) % 2 != 0:
        return None
    out: dict[str, tuple[str, str, str, str, str]] = {}
    for i in range(0, len(parts), 2):
        meta_b = parts[i]
        path_b = parts[i + 1]
        if not meta_b.startswith(b":"):
            return None
        try:
            meta = meta_b[1:].decode("ascii")
            path = path_b.decode("utf-8")
        except UnicodeDecodeError:
            return None
        fields = meta.split(" ")
        if len(fields) != 5 or not path:
            return None
        old_mode, new_mode, old_oid, new_oid, status = fields
        out[path] = (old_mode, new_mode, old_oid.lower(), new_oid.lower(), status)
    return out


def _diff_raw(repo_dir: str, left_oid: str, right_oid: str,
              deadline: float) -> dict[str, tuple[str, str, str, str, str]] | None:
    r = _git_bin(
        repo_dir,
        ["diff", "--raw", "-z", "--no-abbrev", "--no-renames",
         "--ignore-submodules=none", left_oid, right_oid],
        deadline,
    )
    if r is None or r.returncode != 0:
        return None
    return _parse_raw_diff_z(r.stdout or b"")


def compute_pr_snapshot(repo_dir: str, base_sha: str, head_sha: str,
                        *, deadline: float | None = None,
                        raise_on_timeout: bool = False) -> dict | None:
    if not (repo_dir and base_sha and head_sha):
        return None
    dl = deadline if deadline is not None else (time.monotonic() + qa_delta_git_timeout_s())
    try:
        base_oid = _resolve_commit(repo_dir, base_sha, dl)
        if not base_oid:
            return None
        head_oid = _resolve_commit(repo_dir, head_sha, dl)
        if not head_oid:
            return None
        mb = _merge_base(repo_dir, base_oid, head_oid, dl)
        if not mb:
            return None
        head_tree = _resolve_tree(repo_dir, head_oid, dl)
        if not head_tree:
            return None
        files = _diff_raw(repo_dir, mb, head_oid, dl)
        if files is None:
            return None
        return {
            "base_sha": base_oid,
            "head_sha": head_oid,
            "merge_base": mb,
            "head_tree": head_tree,
            "files": files,
        }
    except _SnapshotAbort:
        if raise_on_timeout:
            raise
        return None


def compute_inter_round_delta(prev_snap: dict, cur_snap: dict) -> dict:
    prev_files = dict((prev_snap or {}).get("files") or {})
    cur_files = dict((cur_snap or {}).get("files") or {})
    added = sorted(p for p in cur_files if p not in prev_files)
    removed = sorted(p for p in prev_files if p not in cur_files)
    changed = sorted(p for p in cur_files if p in prev_files and cur_files[p] != prev_files[p])
    unchanged = sorted(p for p in cur_files if p in prev_files and cur_files[p] == prev_files[p])
    base_changed = bool(
        (prev_snap or {}).get("merge_base") != (cur_snap or {}).get("merge_base")
        or (prev_snap or {}).get("base_sha") != (cur_snap or {}).get("base_sha")
    )
    return {
        "patch_identical": not (added or removed or changed),
        "base_changed": base_changed,
        "changed_files": changed,
        "added_files": added,
        "removed_files": removed,
        "unchanged_files": unchanged,
        "unchanged_count": len(unchanged),
        "total_files": len(cur_files),
        "prev_head_sha": str((prev_snap or {}).get("head_sha") or ""),
        "prev_base_sha": str((prev_snap or {}).get("base_sha") or ""),
        "cur_head_sha": str((cur_snap or {}).get("head_sha") or ""),
        "cur_base_sha": str((cur_snap or {}).get("base_sha") or ""),
    }


def compact_review_delta(delta: dict, max_items: int | None = None) -> dict:
    if not isinstance(delta, dict):
        return {}
    default_limit = qa_delta_int_limit("list_max_items")
    if max_items is None:
        limit = default_limit
    else:
        try:
            limit = max(1, int(max_items))
        except (TypeError, ValueError):
            limit = default_limit
    changed = list(delta.get("changed_files") or [])
    added = list(delta.get("added_files") or [])
    removed = list(delta.get("removed_files") or [])
    if "unchanged_count" in delta and delta["unchanged_count"] is not None:
        unchanged_count = int(delta["unchanged_count"])
    else:
        unchanged_count = len(delta.get("unchanged_files") or [])
    if delta.get("total_files") is not None:
        total_files = int(delta["total_files"])
    else:
        total_files = len(changed) + len(added) + unchanged_count
    return {
        "patch_identical": bool(delta.get("patch_identical")),
        "base_changed": bool(delta.get("base_changed")),
        "changed_files": changed[:limit],
        "added_files": added[:limit],
        "removed_files": removed[:limit],
        "changed_count": len(changed),
        "added_count": len(added),
        "removed_count": len(removed),
        "unchanged_count": unchanged_count,
        "total_files": total_files,
        "prev_head_sha": str(delta.get("prev_head_sha") or ""),
        "prev_base_sha": str(delta.get("prev_base_sha") or ""),
        "cur_head_sha": str(delta.get("cur_head_sha") or ""),
        "cur_base_sha": str(delta.get("cur_base_sha") or ""),
    }


def _classify_snapshots(prev_snap: dict, cur_snap: dict, out: dict) -> None:
    delta = compute_inter_round_delta(prev_snap, cur_snap)
    if not cur_snap["files"]:
        out["reason"] = "empty_pr_diff"
        if prev_snap["files"]:
            out["review_delta"] = delta
        return
    out["review_delta"] = delta
    same_mb = prev_snap["merge_base"] == cur_snap["merge_base"]
    same_base = prev_snap["base_sha"] == cur_snap["base_sha"]
    same_tree = prev_snap["head_tree"] == cur_snap["head_tree"]
    if same_mb and same_base and same_tree:
        out.update(
            exact_tree_match=True,
            equivalence_kind="same_base_exact_tree",
            reason="same_base_exact_tree",
            patch_identical=True,
        )
        return
    if not delta["patch_identical"]:
        out.update(equivalence_kind="patch_changed", reason="patch_content_changed")
        return
    out["patch_identical"] = True
    if same_mb and not same_base:
        out.update(equivalence_kind="patch_identical_base_moved", reason="base_tip_moved")
        return
    out.update(equivalence_kind="patch_identical_rebased", reason="patch_identical_rebased")


def _annotate_delta_span(span, out: dict) -> None:
    if span is None:
        return
    try:
        span.set_attribute("qa_delta.reason", str(out.get("reason") or ""))
        span.set_attribute("qa_delta.exact_tree_match", bool(out.get("exact_tree_match")))
        span.set_attribute("qa_delta.elapsed_ms", float(out.get("elapsed_ms") or 0.0))
        delta = out.get("review_delta")
        if isinstance(delta, dict):
            span.set_attribute("qa_delta.base_changed", bool(delta.get("base_changed")))
            span.set_attribute("qa_delta.total_files", int(delta.get("total_files") or 0))
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return


def evaluate_patch_equivalence(repo_dir: str, *, prev_head: str, prev_base: str,
                               cur_head: str, cur_base: str) -> dict:
    started = time.perf_counter()
    budget_s = qa_delta_git_timeout_s()
    deadline = time.monotonic() + budget_s
    out = {
        "exact_tree_match": False,
        "equivalence_kind": "",
        "reason": "",
        "patch_identical": False,
        "review_delta": None,
        "elapsed_ms": 0.0,
    }
    with feature_span("qa.pr_delta", {"qa_delta.budget_s": budget_s}) as span:
        try:
            prev_snap = compute_pr_snapshot(
                repo_dir, prev_base, prev_head, deadline=deadline, raise_on_timeout=True
            )
            if prev_snap is None:
                out["reason"] = "fingerprint_unavailable"
                return out
            cur_snap = compute_pr_snapshot(
                repo_dir, cur_base, cur_head, deadline=deadline, raise_on_timeout=True
            )
            if cur_snap is None:
                out["reason"] = "fingerprint_unavailable"
                return out
            _classify_snapshots(prev_snap, cur_snap, out)
            return out
        except _SnapshotAbort:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            log.warning(
                f"pr patch equivalence timed out (fail-open): budget_s={budget_s} elapsed_ms={elapsed_ms}"
            )
            out["reason"] = "git_timeout"
            return out
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, ImportError):
            log.exception("pr patch equivalence failed (fail-open)")
            out["reason"] = "equivalence_error"
            return out
        finally:
            elapsed_s = max(0.0, time.perf_counter() - started)
            out["elapsed_ms"] = round(elapsed_s * 1000.0, 2)
            observe_evaluate(out["reason"], elapsed_s)
            _annotate_delta_span(span, out)
