from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from src.kernel.config import log

_CONFLICT_START_RE = re.compile(r"^<{7}( .*)?$")
_CONFLICT_END_RE = re.compile(r"^>{7}( .*)?$")
_CONFLICT_SEP_RE = re.compile(r"^={7}$")

_MAX_SCAN_BYTES = 5 * 1024 * 1024

_REBUILT_DOC_PREFIX = "docs/"
_PR_NUMBER_ZERO_RE = re.compile(
    r"^\s*(?:[-*]\s*)?[\"']?pr_number[\"']?\s*:\s*0[\"']?\s*$", re.IGNORECASE)
_META_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?[\"']?(pr_number|issue_number|status|state|merged)[\"']?"
    r"\s*:\s*(.+?)\s*$",
    re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def is_rebuilt_doc(filename: str) -> bool:
    return bool(filename) and filename.startswith(_REBUILT_DOC_PREFIX) \
        and filename.lower().endswith(".md")


def _normalize_patch(patch) -> str:
    if isinstance(patch, dict):
        patch = patch.get("diff")
    return patch if isinstance(patch, str) else ""


def _scan_structure_lines(lines, added=None) -> tuple[dict, dict, dict]:
    fence_open = ""
    pr_zero = 0
    meta_values: dict = {}
    added_meta: dict = {}
    for idx, line in enumerate(lines):
        is_added = True if added is None else bool(added[idx])
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not fence_open:
                fence_open = marker
            elif marker[0] == fence_open[0] and len(marker) >= len(fence_open):
                fence_open = ""
            continue
        if fence_open:
            continue
        if is_added and _PR_NUMBER_ZERO_RE.search(line):
            pr_zero += 1
        m = _META_LINE_RE.match(line)
        if m:
            key = m.group(1).lower()
            value = m.group(2).strip().strip('"').strip("'")
            meta_values.setdefault(key, set()).add(value)
            if is_added:
                added_meta.setdefault(key, set()).add(value)
    conflicts = {k: sorted(v) for k, v in meta_values.items() if len(v) > 1}
    result = {
        "fence_unbalanced": bool(fence_open),
        "pr_number_zero": pr_zero,
        "metadata_conflicts": conflicts,
    }
    return result, meta_values, added_meta


def scan_structure_text(text: str) -> dict:
    return _scan_structure_lines((text or "").splitlines())[0]


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _resulting_with_added_flags(patch: str) -> tuple[list, list]:
    resulting: list = []
    added_flags: list = []
    for line in (patch or "").splitlines():
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        if line.startswith("+") or line.startswith(" "):
            resulting.append(line[1:])
            added_flags.append(line.startswith("+"))
        elif line.startswith("-") or line.startswith("\\"):
            continue
        else:
            resulting.append(line)
            added_flags.append(False)
    return resulting, added_flags


def _added_line_map(patch: str) -> dict:
    added: dict = {}
    new_lineno = None
    for line in (patch or "").splitlines():
        m = _HUNK_RE.match(line)
        if m:
            new_lineno = int(m.group(3))
            continue
        if new_lineno is None:
            continue
        if line.startswith("+"):
            added[new_lineno] = line[1:]
            new_lineno += 1
        elif line.startswith(" "):
            new_lineno += 1
        elif line.startswith("\\"):
            continue
    return added


def _added_flags_from_full_text(patch: str, file_lines: list) -> list | None:
    added = _added_line_map(patch)
    if not added or max(added) > len(file_lines):
        return None
    for lineno, content in added.items():
        if file_lines[lineno - 1] != content:
            return None
    return [(i + 1) in added for i in range(len(file_lines))]


def scan_structure_patch(patch: str, file_text: str | None = None) -> dict:
    resulting, added_flags = _resulting_with_added_flags(patch)
    file_lines = file_text.splitlines() if file_text is not None else None
    full_flags = (_added_flags_from_full_text(patch, file_lines)
                  if file_lines is not None else None)
    if full_flags is not None:
        added_res, result_meta, added_meta = _scan_structure_lines(file_lines, full_flags)
        result_res = added_res
    else:
        added_res, _added_values, added_meta = _scan_structure_lines(resulting, added_flags)
        if file_lines is not None:
            result_res, result_meta, _result_added = _scan_structure_lines(file_lines)
        else:
            result_res, result_meta = added_res, _added_values
    conflicts = {
        k: sorted(v) for k, v in result_meta.items()
        if len(v) > 1 and k in added_meta
    }
    return {
        "fence_unbalanced": result_res["fence_unbalanced"],
        "pr_number_zero": added_res["pr_number_zero"],
        "metadata_conflicts": conflicts,
    }


def _fetch_rebuilt_doc_text(owner: str, repo: str, path: str, ref: str, p: str,
                            token: str) -> str:
    try:
        import base64

        from src.api.git_repo_api import _vcs_req
        from src.api.git_repo_api import _vcs_url
        info = _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + path,
                                            {"ref": ref}, p), token)
        if not isinstance(info, dict):
            return ""
        content = info.get("content")
        if not isinstance(content, str) or not content:
            return ""
        return base64.b64decode(content).decode("utf-8", errors="replace")
    except Exception as e:
        log.warning(f"merge gate read doc content failed (fail-open) {path}: {e}")
        return ""


def _pull_head_ref(owner: str, repo: str, number: int, p: str, token: str) -> str:
    try:
        from src.api.git_repo_api import _vcs_req
        from src.api.git_repo_api import _vcs_url
        pr = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        head = (pr or {}).get("head") or {} if isinstance(pr, dict) else {}
        return head.get("sha") or head.get("ref") or ""
    except Exception as e:
        log.warning(f"merge gate get pull head failed (fail-open) {owner}/{repo}#{number}: {e}")
        return ""


def scan_structure_files(files, file_text_loader=None) -> dict:
    hard_hits: dict = {}
    soft_hits: dict = {}
    details: dict = {}
    if not isinstance(files, list):
        return {"hard_hits": hard_hits, "soft_hits": soft_hits, "details": details}
    for item in files:
        if not isinstance(item, dict):
            continue
        filename = item.get("filename") or item.get("path") or ""
        patch = _normalize_patch(item.get("patch"))
        if not filename or not patch or not is_rebuilt_doc(filename):
            continue
        file_text = None
        if file_text_loader is not None:
            try:
                file_text = file_text_loader(filename) or None
            except Exception:
                file_text = None
        got = scan_structure_patch(patch, file_text=file_text)
        hard_n = int(got.get("pr_number_zero") or 0) + len(got.get("metadata_conflicts") or {})
        if hard_n:
            hard_hits[filename] = hard_n
        if got.get("fence_unbalanced"):
            soft_hits[filename] = 1
        if hard_n or got.get("fence_unbalanced"):
            details[filename] = got
    return {"hard_hits": hard_hits, "soft_hits": soft_hits, "details": details}


def scan_text(text: str) -> dict:
    hard = soft = 0
    for line in text.splitlines():
        if _CONFLICT_START_RE.match(line) or _CONFLICT_END_RE.match(line):
            hard += 1
        elif _CONFLICT_SEP_RE.match(line):
            soft += 1
    return {"hard": hard, "soft": soft}


def scan_patch(patch: str) -> dict:
    hard = soft = 0
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            stripped = line[1:]
            if _CONFLICT_START_RE.match(stripped) or _CONFLICT_END_RE.match(stripped):
                hard += 1
            elif _CONFLICT_SEP_RE.match(stripped):
                soft += 1
    return {"hard": hard, "soft": soft}


def scan_pull_files(files) -> dict:
    hard_hits: dict = {}
    soft_hits: dict = {}
    if not isinstance(files, list):
        return {"hard_hits": hard_hits, "soft_hits": soft_hits}
    for item in files:
        if not isinstance(item, dict):
            continue
        filename = item.get("filename") or item.get("path") or ""
        patch = item.get("patch")
        if isinstance(patch, dict):
            patch = patch.get("diff")
        if not filename or not isinstance(patch, str) or not patch:
            continue
        r = scan_patch(patch)
        if r["hard"]:
            hard_hits[filename] = r["hard"]
        if r["soft"]:
            soft_hits[filename] = r["soft"]
    return {"hard_hits": hard_hits, "soft_hits": soft_hits}


def _pull_files_all_pages(owner: str, repo: str, number: int, p: str, token: str) -> list:
    from src.api.git_repo_api import _pull_files_fetch_all
    files, _hint, complete = _pull_files_fetch_all(owner, repo, number, p, token)
    if not complete:
        log.warning(f"merge gate: pull files incomplete {owner}/{repo}#{number} "
                    f"files={len(files)}（页数封顶/上游截断/形态未知）；冲突扫描可能不完整")
    return files


def get_pull_base(owner: str, repo: str, number: int, p: str, token: str) -> dict:
    try:
        from src.api.git_repo_api import _vcs_req
        from src.api.git_repo_api import _vcs_url
        pr = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        base = (pr or {}).get("base") or {} if isinstance(pr, dict) else {}
        return {"ref": base.get("ref") or "", "sha": base.get("sha") or ""}
    except Exception as e:
        log.warning(f"merge gate get pull base failed (fail-open) {owner}/{repo}#{number}: {e}")
        return {"ref": "", "sha": ""}


def _merge_result(hits: dict, structure: dict) -> dict:
    hard_hits = {**hits["hard_hits"], **structure["hard_hits"]}
    soft_hits = {**hits["soft_hits"], **structure["soft_hits"]}
    decision = "blocked" if hard_hits else ("warned" if soft_hits else "passed")
    return {
        "decision": decision,
        "hard_hits": hard_hits,
        "soft_hits": soft_hits,
        "conflict_hard_hits": hits["hard_hits"],
        "conflict_soft_hits": hits["soft_hits"],
        "structure_hard_hits": structure["hard_hits"],
        "structure_soft_hits": structure["soft_hits"],
        "structure_details": structure["details"],
    }


def run_merge_gate(owner: str, repo: str, number: int, p: str, token: str) -> dict:
    empty = {"decision": "passed", "hard_hits": {}, "soft_hits": {},
             "conflict_hard_hits": {}, "conflict_soft_hits": {},
             "structure_hard_hits": {}, "structure_soft_hits": {},
             "structure_details": {}}
    try:
        files = _pull_files_all_pages(owner, repo, number, p, token)
        hits = scan_pull_files(files)
        _has_doc = any(isinstance(it, dict)
                       and is_rebuilt_doc(it.get("filename") or it.get("path") or "")
                       for it in (files or []))
        _loader = None
        if _has_doc:
            _head_ref = _pull_head_ref(owner, repo, number, p, token)
            if _head_ref:
                _loader = lambda fn: _fetch_rebuilt_doc_text(
                    owner, repo, fn, _head_ref, p, token)
        structure = scan_structure_files(files, file_text_loader=_loader)
        return _merge_result(hits, structure)
    except Exception as e:
        log.warning(f"merge gate scan failed (fail-open) {owner}/{repo}#{number}: {e}")
        return {**empty, "decision": "error"}


def run_post_merge_gate(owner: str, repo: str, number: int, p: str, token: str,
                        base_ref: str = "", base_sha: str = "", merge_sha: str = "") -> dict:
    empty = {"decision": "passed", "hard_hits": {}, "soft_hits": {},
             "conflict_hard_hits": {}, "conflict_soft_hits": {},
             "structure_hard_hits": {}, "structure_soft_hits": {},
             "structure_details": {}}
    try:
        from src.api.git_repo_api import _vcs_req
        from src.api.git_repo_api import _vcs_url
        files = None
        if base_ref:
            commits = _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits",
                                                  {"sha": base_ref, "per_page": 1}, p), token)
            tip = ""
            if isinstance(commits, list) and commits and isinstance(commits[0], dict):
                tip = commits[0].get("sha") or ""
            if base_sha and tip and tip != base_sha:
                cmp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/compare/{base_sha}...{tip}",
                                                  None, p), token)
                if isinstance(cmp, dict):
                    files = cmp.get("files")
        if not files and merge_sha:
            detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/commits/{merge_sha}", None, p),
                              token)
            if isinstance(detail, dict):
                files = detail.get("files")
        if not files:
            return empty
        hits = scan_pull_files(files)
        structure = scan_structure_files(files)
        return _merge_result(hits, structure)
    except Exception as e:
        log.warning(f"merge gate post-merge scan failed (fail-open) {owner}/{repo}#{number}: {e}")
        return {**empty, "decision": "error"}


def record_gate_log(repo_key: str, pr_number: int, phase: str, decision: str,
                    hits: dict | None = None) -> None:
    try:
        import json

        from src.kernel.session_manager import db_lock
        from src.domains.insight import public as _in_mg
        _gid = str(uuid.uuid4())
        _now_iso = datetime.now(timezone.utc).isoformat()
        with db_lock:
            _in_mg.merge_gate_log_insert(
                _gid, repo_key or "", int(pr_number or 0), phase or "", decision or "",
                json.dumps(hits or {}, ensure_ascii=False), _now_iso)
    except Exception as e:
        log.warning(f"merge gate log write failed {repo_key}#{pr_number}: {e}")
